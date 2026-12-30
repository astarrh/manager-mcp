"""Bank statement import: draft, approve, post, verify.

Every check here is plain arithmetic and lookup, never model judgement:

* draft_statement   balance gate, duplicate check, division mismatch flags. Writes nothing
                    to Manager. Saves the draft on this computer under an approval code.
* post_statement    posts exactly the saved draft, or refuses.
* verify_statement  reads Manager back and compares it with the draft, line by line.

How an account is posted depends on where it lives in Manager:

* Chart of Accounts account     -> journal entries, division on both sides.
* Bank and Cash Accounts account -> receipts, payments and inter account transfers. Manager
  accepts a journal entry naming one of these, but puts that side in Suspense.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from manager_mcp.client import ManagerApiError, ManagerClient, ManagerUnavailableError
from manager_mcp.scopes import WritePolicy, WritesDeniedError

DRAFT_DIR_ENV = "MANAGER_MCP_DRAFT_DIR"
CASH_ACCOUNTS_ENV = "MANAGER_MCP_CASH_ACCOUNTS"
DUPLICATE_WINDOW_DAYS = 5
UNASSIGNED = "(no division)"
_PAGE = 500
_ZERO = Decimal("0.00")

# Manager's built-in accounts have the same keys in every business.
SYSTEM_ACCOUNTS = {
    "6d4af96a-0959-4bb2-9160-fa825ec67c43": "Cash & cash equivalents",
    "ac4ab22b-0fbd-485f-8434-d25745b9be22": "Interdivisional loan",
    "b300e679-cf46-4c99-bef0-cfa5cb3e0271": "Inter Account Transfers",
    "74dfd025-d68e-4a99-9c78-5d43e17c0e09": "Retained earnings",
    "11211c9e-0988-4d16-8bf2-fa39487123aa": "Suspense",
}


# --- parsing -------------------------------------------------------------------------


def parse_money(value: Any, what: str) -> Decimal:
    """Exact cents. Accepts 12.5, "1,234.50", "$5" and "(12.00)" for negatives."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{what}: an amount is required.")
    text = str(value).strip().replace(",", "").replace("$", "")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{what}: {value!r} is not an amount.") from exc
    if not amount.is_finite() or amount != amount.quantize(_ZERO):
        raise ValueError(f"{what}: {value!r} must be an amount in whole cents.")
    return amount.quantize(_ZERO)


def parse_date(value: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ValueError(f"{what}: {value!r} must be a date like 2026-11-30.") from exc


def _api_money(raw: Any) -> Decimal:
    if isinstance(raw, dict):
        raw = raw.get("value")
    return Decimal(str(raw or 0)).quantize(_ZERO)


def _sha(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def cash_account_owners() -> dict[str, str]:
    """MANAGER_MCP_CASH_ACCOUNTS: 'Account = Division; Account = Division'."""
    owners: dict[str, str] = {}
    for part in os.environ.get(CASH_ACCOUNTS_ENV, "").split(";"):
        if not part.strip():
            continue
        account, sep, division = (p.strip() for p in part.rpartition("="))
        if not (sep and account and division):
            raise ValueError(f"{CASH_ACCOUNTS_ENV}: {part.strip()!r} must be 'Account = Division'.")
        owners[account] = division
    return owners


# --- reading Manager -----------------------------------------------------------------


async def _all(client: ManagerClient, path: str, items_key: str, *fields: str) -> list[dict]:
    rows: list[dict] = []
    while True:
        params: dict[str, Any] = {"skip": len(rows), "pageSize": _PAGE}
        if fields:
            params["fields"] = list(fields)
        body = await client.get(path, params=params)
        page = (body or {}).get(items_key) or []
        rows += page
        if not page or len(rows) >= int((body or {}).get("totalRecords") or 0):
            return rows


class Setup:
    """Accounts and divisions, looked up by key, name, or 'code - name'."""

    def __init__(self, banks: list[dict], ledger: list[dict], divisions: list[dict]) -> None:
        self.banks = banks
        self.ledger = [a for a in ledger if a["key"] not in SYSTEM_ACCOUNTS]
        self.divisions = divisions

    @classmethod
    async def load(cls, client: ManagerClient) -> Setup:
        coa = await client.get("/chart-of-accounts")
        return cls(
            await _all(
                client,
                "/bank-and-cash-accounts",
                "bankAndCashAccounts",
                *("Name", "Code", "Division", "ActualBalance"),
            ),
            (coa or {}).get("chartOfAccounts") or [],
            await _all(client, "/divisions", "divisions", "Name", "Code"),
        )

    def key_of(self, shown: Any, kind: str) -> str:
        """Turn a name shown in a Manager list back into its key.

        The same name can exist as a bank account and a ledger account, so the caller says
        which one the list shows: transaction lines name ledger accounts, transfers banks.
        """
        if isinstance(shown, dict):
            return str(shown.get("key"))
        text = _norm(shown)
        for row in self.banks if kind == "bank" else self.ledger:
            if text in self.aliases(row):
                return row["key"]
        return text

    def division_key_of(self, shown: Any) -> str | None:
        text = _norm(shown)
        for row in self.divisions:
            if text in self.aliases(row):
                return row["key"]
        return text or None

    @staticmethod
    def aliases(row: dict) -> set[str]:
        name, code = row.get("name"), row.get("code")
        out = {_norm(name)}
        if code:
            out.add(_norm(f"{code} - {name}"))
        return out

    def _find(self, rows: list[dict], wanted: Any, what: str) -> dict | None:
        text = _norm(wanted)
        hits = [r for r in rows if r["key"] == wanted or text in self.aliases(r)]
        if len(hits) > 1:
            raise ValueError(f"{what} {wanted!r} matches more than one record; rename one.")
        return hits[0] if hits else None

    def account(self, wanted: Any) -> tuple[str, dict]:
        """('bank' | 'ledger', row)."""
        bank = self._find(self.banks, wanted, "Account")
        ledger = self._find(self.ledger, wanted, "Account")
        if bank and ledger:
            raise ValueError(
                f"Account {wanted!r} is in both the Chart of Accounts (key {ledger['key']}) and "
                f"Bank and Cash Accounts (key {bank['key']}). Use the key, or rename one."
            )
        if bank:
            return "bank", bank
        if ledger:
            return "ledger", ledger
        system = {_norm(n) for n in SYSTEM_ACCOUNTS.values()}
        if wanted in SYSTEM_ACCOUNTS or _norm(wanted) in system:
            raise ValueError(f"Account {wanted!r} is kept by Manager itself; choose another.")
        raise ValueError(f"Account {wanted!r} is not in Manager.")

    def division(self, wanted: Any) -> dict:
        row = self._find(self.divisions, wanted, "Division")
        if row is None:
            raise ValueError(f"Division {wanted!r} is not in Manager.")
        return row


async def _journal_lines(client: ManagerClient) -> list[dict]:
    return await _all(
        client,
        "/journal-entry-lines",
        "journalEntryLines",
        *("Date", "Reference", "Narration", "Account", "LineDescription"),
        *("Division", "Debit", "Credit"),
    )


async def _cash_lines(client: ManagerClient, stem: str) -> list[dict]:
    return await _all(
        client,
        f"/{stem}-lines",
        f"{stem}Lines",
        *("Date", "Reference", "BankOrCashAccount", "Description", "Account"),
        *("Division", "Amount"),
    )


async def _transfers(client: ManagerClient) -> list[dict]:
    return await _all(
        client,
        "/inter-account-transfers",
        "interAccountTransfers",
        *("Date", "Reference", "PaidFrom", "ReceivedIn", "Description", "Amount"),
    )


def _is(row: dict, value: Any) -> bool:
    """Does a name (or {key, name}) from a Manager list point at this account?"""
    if isinstance(value, dict):
        return value.get("key") == row["key"]
    return _norm(value) in Setup.aliases(row)


async def _movements(client: ManagerClient, kind: str, account: dict) -> list[dict[str, Any]]:
    """Everything already in Manager that changed this account. Money in is positive."""
    out: list[dict[str, Any]] = []

    def add(row: dict, amount: Decimal, record: str, text: Any) -> None:
        out.append(
            {
                "date": parse_date(row.get("date"), "Manager record"),
                "amount": amount,
                "reference": row.get("reference") or "",
                "description": text or "",
                "record": record,
                "division": row.get("division"),
            }
        )

    if kind == "bank":
        for path, key, field, sign, record in (
            ("/receipts", "receipts", "ReceivedIn", 1, "receipt"),
            ("/payments", "payments", "PaidFrom", -1, "payment"),
        ):
            for row in await _all(
                client, path, key, "Date", "Reference", field, "Description", "Amount"
            ):
                if _is(account, row.get(field[0].lower() + field[1:])):
                    add(row, sign * _api_money(row.get("amount")), record, row.get("description"))
        for row in await _transfers(client):
            amount = _api_money(row.get("amount"))
            if _is(account, row.get("receivedIn")):
                add(row, amount, "transfer", row.get("description"))
            if _is(account, row.get("paidFrom")):
                add(row, -amount, "transfer", row.get("description"))
        return out

    for row in await _journal_lines(client):
        if _is(account, row.get("account")):
            amount = _api_money(row.get("debit")) - _api_money(row.get("credit"))
            add(row, amount, "journal entry", row.get("narration"))
    for stem, sign in (("receipt", -1), ("payment", 1)):
        for row in await _cash_lines(client, stem):
            if _is(account, row.get("account")):
                add(row, sign * _api_money(row.get("amount")), stem, row.get("description"))
    return out


async def _balance_now(
    client: ManagerClient, kind: str, account: dict, moves: list[dict]
) -> Decimal:
    if kind == "bank":
        return _api_money(account.get("actualBalance"))
    start = _ZERO
    for row in await _all(
        client,
        "/balance-sheet-account-starting-balance-list",
        "balanceSheetAccountStartingBalanceList",
        *("BalanceSheetAccount", "Debit", "Credit"),
    ):
        if _is(account, row.get("balanceSheetAccount")):
            start += _api_money(row.get("debit")) - _api_money(row.get("credit"))
    return start + sum((m["amount"] for m in moves), _ZERO)


# --- planning ------------------------------------------------------------------------


def _account_tag(account_key: str) -> str:
    return f"ST-{_sha(account_key)[:4]}-"


def _splits(
    setup: Setup, kind: str, txn: dict, amount: Decimal, label: str
) -> tuple[list[dict[str, Any]], list[str]]:
    questions: list[str] = []
    raw = txn.get("splits") or [
        {"account": txn.get("account"), "division": txn.get("division"), "amount": amount}
    ]
    out: list[dict[str, Any]] = []
    for part in raw:
        part_amount = parse_money(part.get("amount"), f"{label} split")
        entry: dict[str, Any] = {
            "amount": part_amount,
            "account": None,
            "account_key": None,
            "account_kind": None,
            "division": None,
            "division_key": None,
        }
        out.append(entry)
        if not part.get("account"):
            questions.append("Which account?")
        else:
            try:
                other_kind, row = setup.account(part["account"])
            except ValueError as exc:
                questions.append(str(exc))
            else:
                entry.update(account=row["name"], account_key=row["key"], account_kind=other_kind)
                if other_kind == "bank":
                    if kind != "bank":
                        questions.append(
                            f"{row['name']} is under Bank and Cash Accounts but this statement's "
                            "account is not, so Manager cannot record a transfer between them."
                        )
                    elif len(raw) > 1:
                        questions.append("A transfer cannot be one part of a split.")
                    entry["division"] = row.get("division")
                    continue
        division = part.get("division")
        if _norm(division) == "none":
            continue
        if not division:
            questions.append("Which division?")
            continue
        try:
            found = setup.division(division)
        except ValueError as exc:
            questions.append(str(exc))
        else:
            entry.update(division=found["name"], division_key=found["key"])
    if sum((s["amount"] for s in out), _ZERO) != amount:
        questions.append("The splits do not add up to the transaction amount.")
    return out, questions


def _owner_of(setup: Setup, account: dict) -> str | None:
    for name, division in cash_account_owners().items():
        if name == account["key"] or _norm(name) in setup.aliases(account):
            return division
    return None


async def build_plan(client: ManagerClient, statement: dict[str, Any]) -> dict[str, Any]:
    """Check a statement against Manager. Reads only."""
    if not isinstance(statement, dict):
        raise ValueError("statement must be an object.")
    transactions = statement.get("transactions")
    if not isinstance(transactions, list) or not transactions:
        raise ValueError("statement.transactions must list at least one transaction.")
    start = parse_date(statement.get("period_start"), "period_start")
    end = parse_date(statement.get("period_end"), "period_end")
    opening = parse_money(statement.get("opening_balance"), "opening_balance")
    closing = parse_money(statement.get("closing_balance"), "closing_balance")
    if end < start:
        raise ValueError("period_end is before period_start.")

    setup = await Setup.load(client)
    kind, account = setup.account(statement.get("account"))
    blockers: list[str] = []
    warnings: list[str] = []

    home, home_key = None, None
    if kind == "bank" and account.get("division"):
        row = setup.division(account["division"])
        home, home_key = row["name"], row["key"]
        stated = statement.get("home_division")
        if stated and setup.division(stated)["key"] != home_key:
            blockers.append(
                f"The statement says {account['name']} belongs to {stated!r}, but Manager says "
                f"{home!r}."
            )
    elif kind == "bank":
        blockers.append(
            f"{account['name']} has no division in Manager. Edit the account there and set one."
        )
    elif stated := statement.get("home_division") or _owner_of(setup, account):
        row = setup.division(stated)
        home, home_key = row["name"], row["key"]
    else:
        blockers.append(f"home_division is required: which division owns {account['name']}?")

    moves = await _movements(client, kind, account)
    unused = list(moves)
    tag = _account_tag(account["key"])
    seen: Counter[tuple[date, Decimal]] = Counter()
    items: list[dict[str, Any]] = []
    for number, txn in enumerate(transactions, 1):
        label = f"Transaction {number}"
        when = parse_date(txn.get("date"), label)
        amount = parse_money(txn.get("amount"), label)
        if amount == 0:
            raise ValueError(f"{label}: the amount is zero.")
        # A card purchase can be billed in a later cycle: date is when it was made, posted is
        # when this statement counts it.
        billed = parse_date(txn["posted"], f"{label} posted") if txn.get("posted") else when
        if not start <= billed <= end:
            blockers.append(
                f"{label} is dated {billed}, outside the statement period. If this statement "
                "bills an earlier purchase, keep its date and set posted to the billing date."
            )
        elif billed < when:
            blockers.append(f"{label}: posted is before the transaction date.")
        seen[(when, amount)] += 1
        # Same account, day, amount and position give the same reference on every run,
        # so a statement that is loaded twice is recognised even if its text was edited.
        reference = tag + _sha(account["key"], when, amount, seen[(when, amount)])[:8]
        splits, questions = _splits(setup, kind, txn, amount, label)
        is_transfer = kind == "bank" and splits[0]["account_kind"] == "bank"
        if is_transfer and splits[0]["account_key"] == account["key"]:
            questions.append("A transfer cannot go to the same account.")
        items.append(
            {
                "number": number,
                "date": when,
                "amount": amount,
                "description": str(txn.get("description") or "").strip(),
                "reference": reference,
                "record": (
                    "journal entry"
                    if kind == "ledger"
                    else "transfer"
                    if is_transfer
                    else "receipt"
                    if amount > 0
                    else "payment"
                ),
                "splits": splits,
                "questions": questions,
                "decision": _norm(txn.get("duplicate")),
                "existing": None,
                "status": "new",
            }
        )

    for item in items:  # exact matches claim their record first
        hit = next((m for m in unused if m["reference"] == item["reference"]), None)
        if hit:
            unused.remove(hit)
            item.update(status="already_posted", existing=hit)
    for item in items:
        if item["status"] != "new":
            continue
        near = [
            m
            for m in unused
            if m["amount"] == item["amount"]
            and not m["reference"].startswith(tag)
            and abs((m["date"] - item["date"]).days) <= DUPLICATE_WINDOW_DAYS
        ]
        if not near or item["decision"] == "post":
            continue
        hit = min(near, key=lambda m: abs((m["date"] - item["date"]).days))
        unused.remove(hit)
        item["existing"] = hit
        item["status"] = "covered" if item["decision"] == "skip" else "possible_duplicate"

    doubtful = [str(i["number"]) for i in items if i["status"] == "possible_duplicate"]
    if doubtful:
        blockers.append(
            f"{len(doubtful)} transaction(s) may already be in Manager: {', '.join(doubtful)}. "
            'Ask the person, then set duplicate to "skip" (same) or "post" (different).'
        )
    for item in items:
        if item["status"] == "new" and item["questions"]:
            item["status"] = "needs_answer"
            blockers.append(f"Transaction {item['number']}: {' '.join(item['questions'])}")

    total = sum((i["amount"] for i in items), _ZERO)
    if opening + total != closing:
        blockers.insert(
            0,
            f"The statement does not balance: {opening} + {total} = {opening + total}, but the "
            f"closing balance is {closing}. Off by {closing - opening - total}.",
        )

    # A record matched to this statement belongs to it, even if Manager dates it a day or two
    # outside the period (a card payment that leaves the bank the next day, a late billing).
    now = await _balance_now(client, kind, account, moves)
    matched = {id(i["existing"]) for i in items if i["existing"]}
    mine = [m for m in moves if id(m) in matched or start <= m["date"] <= end]
    later = [m for m in moves if m["date"] > end and id(m) not in matched]
    at_end = now - sum((m["amount"] for m in later), _ZERO)
    before = at_end - sum((m["amount"] for m in mine), _ZERO)
    after = at_end + sum(
        (i["amount"] for i in items if i["status"] not in ("already_posted", "covered")), _ZERO
    )
    if before != opening:
        warnings.append(
            f"Manager has {before} at the start of the period; the statement opens at {opening}. "
            "Something earlier is missing or extra."
        )
    extras = [m for m in unused if start <= m["date"] <= end]
    if extras:
        warnings.append(f"{len(extras)} record(s) in Manager are not on this statement.")
    if after != closing:
        warnings.append(
            f"After posting, Manager would show {after}; the statement closes at {closing}."
        )

    if kind == "ledger" and home:
        loose = [
            m
            for m in moves
            if m["record"] == "journal entry" and setup.division_key_of(m["division"]) != home_key
        ]
        if loose:
            warnings.append(
                f"{len(loose)} existing journal line(s) on {account['name']} are not marked "
                f"{home}, so Manager's division reports do not count that cash as {home}'s. "
                f"First: {min(m['date'] for m in loose)}, last: {max(m['date'] for m in loose)}."
            )

    mismatches, owed = _mismatches(items, home, await _asset_accounts(client, items, home))
    return {
        "account": account["name"],
        "account_key": account["key"],
        "account_kind": kind,
        "home_division": home,
        "home_division_key": home_key,
        "period_start": start,
        "period_end": end,
        "opening_balance": opening,
        "closing_balance": closing,
        "items": items,
        "blockers": blockers,
        "warnings": warnings,
        "division_mismatches": mismatches,
        "to_settle": owed,
        "extras": extras,
        "manager_opening": before,
        "manager_closing_now": at_end,
        "manager_closing_after": after,
    }


async def _asset_accounts(client: ManagerClient, items: list[dict], home: str | None) -> set[str]:
    """Balance sheet accounts among the mismatched lines: these are moves, not costs."""
    keys = {
        s["account_key"]
        for i in items
        for s in i["splits"]
        if s["account_kind"] == "ledger" and s["division"] != home
    }
    found = set()
    for key in sorted(keys):
        try:
            await client.get(f"/balance-sheet-account-form/{key}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
        else:
            found.add(key)
    return found


def _mismatches(
    items: list[dict], home: str | None, assets: set[str]
) -> tuple[list[dict], list[dict]]:
    found: list[dict[str, Any]] = []
    net: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for item in items:
        if item["questions"]:
            continue
        for part in item["splits"]:
            other = part["division"] or UNASSIGNED
            if part["account_key"] is None or other == (home or UNASSIGNED):
                continue
            amount = part["amount"]
            transfer = item["record"] == "transfer" or part["account_key"] in assets
            note = (
                f"Transfer between {home} and {other}."
                if transfer
                else f"{home} received money belonging to {other}."
                if amount > 0
                else f"{home} paid a cost belonging to {other}."
            )
            found.append(
                {
                    "number": item["number"],
                    "date": item["date"],
                    "amount": amount,
                    "description": item["description"],
                    "account_division": home,
                    "transaction_division": other,
                    "note": note,
                }
            )
            if not transfer:
                net[other] += amount
    owed = [
        {
            "from": home if amount > 0 else other,
            "to": other if amount > 0 else home,
            "amount": abs(amount),
        }
        for other, amount in sorted(net.items())
        if amount
    ]
    return found, owed


# --- posting -------------------------------------------------------------------------


def _payload(plan: dict, item: dict) -> tuple[str, dict[str, Any]]:
    head: dict[str, Any] = {"Date": item["date"].isoformat(), "Reference": item["reference"]}
    text = item["description"]
    if item["record"] == "journal entry":
        lines = [_debit_credit(plan["account_key"], plan["home_division_key"], item["amount"])]
        lines += [
            _debit_credit(s["account_key"], s["division_key"], -s["amount"])
            for s in item["splits"]
        ]
        return "/journal-entry-form", {**head, "Narration": text, "Lines": lines}
    head["Description"] = text
    if item["record"] == "transfer":
        ends = [item["splits"][0]["account_key"], plan["account_key"]]
        source, target = ends if item["amount"] > 0 else reversed(ends)
        value = float(abs(item["amount"]))
        return "/inter-account-transfer-form", {
            **head,
            "PaidFrom": source,
            "ReceivedIn": target,
            "CreditAmount": value,
            "DebitAmount": value,
        }
    sign = 1 if item["amount"] > 0 else -1
    lines = []
    for part in item["splits"]:
        line = {"Account": part["account_key"], "Amount": float(sign * part["amount"])}
        if part["division_key"]:
            line["Division"] = part["division_key"]
        lines.append(line)
    if sign > 0:
        return "/receipt-form", {**head, "ReceivedIn": plan["account_key"], "Lines": lines}
    return "/payment-form", {**head, "PaidFrom": plan["account_key"], "Lines": lines}


def _debit_credit(account: str, division: str | None, amount: Decimal) -> dict[str, Any]:
    line: dict[str, Any] = {"Account": account}
    line["Debit" if amount > 0 else "Credit"] = float(abs(amount))
    if division:
        line["Division"] = division
    return line


def _new_items(plan: dict) -> list[dict]:
    return [i for i in plan["items"] if i["status"] == "new"]


def _fingerprint(plan: dict) -> str:
    return _sha(
        plan["account_key"],
        plan["opening_balance"],
        plan["closing_balance"],
        json.dumps([_payload(plan, i) for i in _new_items(plan)], sort_keys=True),
    )[:12]


def _draft_path(code: str) -> Path:
    if not re.fullmatch(r"d?[0-9a-f]{12}", code or ""):
        raise ValueError("Use the approval_code or draft_id from draft_statement.")
    root = os.environ.get(DRAFT_DIR_ENV, "").strip()
    return (Path(root) if root else Path.home() / ".manager-mcp" / "drafts") / f"{code}.json"


def _load_draft(code: str) -> dict[str, Any]:
    path = _draft_path(code)
    if not path.is_file():
        raise ValueError(f"No draft has the code {code}. Run draft_statement first.")
    return json.loads(path.read_text(encoding="utf-8"))


async def draft_statement(client: ManagerClient, statement: dict[str, Any]) -> dict[str, Any]:
    plan = await build_plan(client, statement)
    out = {"status": "blocked" if plan["blockers"] else "ready", **_public(plan)}
    if plan["blockers"]:
        # A different kind of code: post_statement does not accept it.
        out["draft_id"] = "d" + _sha(json.dumps(statement, default=str, sort_keys=True))[:12]
        _save_draft(out["draft_id"], statement)
        return out
    if not _new_items(plan):
        out["status"] = "nothing_to_post"
    out["approval_code"] = _fingerprint(plan)
    _save_draft(out["approval_code"], statement)
    return out


def _save_draft(code: str, statement: dict[str, Any]) -> None:
    path = _draft_path(code)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(statement, default=str, indent=1), encoding="utf-8")


async def revise_draft(
    client: ManagerClient,
    draft: str,
    changes: dict[str, dict[str, Any]] | None = None,
    skip_all_duplicates: bool = False,
) -> dict[str, Any]:
    """Answer questions on a saved draft without sending the whole statement again."""
    statement = _load_draft(draft)
    rows = statement["transactions"]
    allowed = {"account", "division", "description", "duplicate", "splits", "posted"}
    for number, change in (changes or {}).items():
        if not 1 <= int(number) <= len(rows):
            raise ValueError(f"This draft has no transaction {number}.")
        if bad := sorted(set(change) - allowed):
            raise ValueError(
                f"{bad} cannot be changed here. Dates and amounts come from the statement: to fix "
                "a misread one, draft the statement again."
            )
        rows[int(number) - 1].update(change)
    if skip_all_duplicates:
        for item in (await build_plan(client, statement))["items"]:
            if item["status"] == "possible_duplicate":
                rows[item["number"] - 1]["duplicate"] = "skip"
    return await draft_statement(client, statement)


def _require_scope(plan: dict, policy: WritePolicy) -> None:
    scope = "ledger" if plan["account_kind"] == "ledger" else "banking"
    if scope not in policy.effective_write_scopes:
        raise WritesDeniedError(
            f"Posting to {plan['account']} requires {scope!r} in MANAGER_MCP_WRITE_SCOPES."
        )


async def post_statement(
    client: ManagerClient, policy: WritePolicy, approval_code: str
) -> dict[str, Any]:
    if approval_code.startswith("d") and len(approval_code) == 13:
        raise ValueError("That is a draft_id for a blocked draft. Clear its blockers first.")
    plan = await build_plan(client, _load_draft(approval_code))
    _require_scope(plan, policy)
    items = _new_items(plan)
    if plan["blockers"] or _fingerprint(plan) != approval_code:
        return {
            "status": "refused",
            "posted": 0,
            "reason": "Manager has changed since this draft was approved. Nothing was posted. "
            "Draft the statement again and get a new approval.",
            "blockers": plan["blockers"],
        }
    for done, item in enumerate(items):
        path, body = _payload(plan, item)
        try:
            await client.post(path, json=body)
        except (ManagerUnavailableError, ManagerApiError, httpx.HTTPStatusError) as exc:
            return {
                "status": "stopped",
                "posted": done,
                "not_posted": len(items) - done,
                "failed_on": item["number"],
                "reason": f"{exc}",
                "next_step": "Draft the statement again. Whatever was saved is recognised and "
                "skipped, so nothing is entered twice.",
            }
    return {"posted": len(items), **await verify_statement(client, approval_code)}


# --- verifying -----------------------------------------------------------------------


async def verify_statement(client: ManagerClient, approval_code: str) -> dict[str, Any]:
    """Compare Manager's own transaction lines with the draft."""
    plan = await build_plan(client, _load_draft(approval_code))
    setup = await Setup.load(client)
    actual: dict[str, list[tuple]] = defaultdict(list)
    if plan["account_kind"] == "ledger":
        for row in await _journal_lines(client):
            amount = _api_money(row.get("debit")) - _api_money(row.get("credit"))
            actual[row.get("reference") or ""].append(
                (
                    setup.key_of(row.get("account"), "ledger"),
                    setup.division_key_of(row.get("division")),
                    amount,
                )
            )
    else:
        for stem, sign in (("receipt", 1), ("payment", -1)):
            for row in await _cash_lines(client, stem):
                actual[row.get("reference") or ""].append(
                    (
                        setup.key_of(row.get("account"), "ledger"),
                        setup.division_key_of(row.get("division")),
                        sign * _api_money(row.get("amount")),
                    )
                )
        for row in await _transfers(client):
            for field in ("paidFrom", "receivedIn"):
                actual[row.get("reference") or ""].append((setup.key_of(row[field], "bank"),))

    problems: list[str] = []
    for item in plan["items"]:
        if item["status"] == "covered":
            continue
        if item["status"] != "already_posted":
            item["status"] = "missing"
            problems.append(f"Transaction {item['number']} is not in Manager.")
            continue
        if item["existing"]["amount"] != item["amount"] or item["existing"]["date"] != item["date"]:
            item["status"] = "different"
            problems.append(f"Transaction {item['number']}: the date or amount differs in Manager.")
        if Counter(actual[item["reference"]]) != Counter(_expected(plan, item)):
            item["status"] = "different"
            problems.append(
                f"Transaction {item['number']}: the account, division or line amounts in Manager "
                "are not the ones approved."
            )
    for extra in plan["extras"]:
        problems.append(
            f"Manager has a {extra['record']} on {extra['date']} for {extra['amount']} "
            f"({extra['description'] or 'no description'}) that is not on the statement."
        )
    if plan["manager_closing_now"] != plan["closing_balance"]:
        problems.append(
            f"Closing balance: Manager {plan['manager_closing_now']}, statement "
            f"{plan['closing_balance']}."
        )
    balances = await division_balances(client)
    status = "differences_found" if problems else "matched"
    return {
        "status": status,
        "problems": problems,
        "manager_closing_balance": str(plan["manager_closing_now"]),
        "statement_closing_balance": str(plan["closing_balance"]),
        "report_markdown": _report(plan, status, problems, balances),
    }


def _expected(plan: dict, item: dict) -> list[tuple]:
    if item["record"] == "transfer":
        return [
            (plan["account_key"],),
            (item["splits"][0]["account_key"],),
        ]
    sign = -1 if item["record"] == "journal entry" else 1
    lines = [(s["account_key"], s["division_key"], sign * s["amount"]) for s in item["splits"]]
    if item["record"] == "journal entry":
        lines.append((plan["account_key"], plan["home_division_key"], item["amount"]))
    return lines


# --- division balances ---------------------------------------------------------------


async def division_balances(
    client: ManagerClient, cash_ledger_accounts: list[str] | None = None
) -> dict[str, Any]:
    """Cash per division, and what divisions owe each other, from Manager's own lines.

    Without a list, uses the accounts named in MANAGER_MCP_CASH_ACCOUNTS.
    """
    setup = await Setup.load(client)
    if cash_ledger_accounts is None:
        cash_ledger_accounts = list(cash_account_owners())
    names = {alias: d["name"] for d in setup.divisions for alias in setup.aliases(d)}
    cash: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    due: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    owner: dict[str, str] = {}
    for bank in setup.banks:
        division = bank.get("division") or UNASSIGNED
        cash[division] += _api_money(bank.get("actualBalance"))
        for alias in setup.aliases(bank):
            owner[alias] = division

    def whose(value: Any) -> str:
        return owner.get(_norm(value.get("name") if isinstance(value, dict) else value), UNASSIGNED)

    def label(value: Any) -> str:
        return names.get(_norm(value), value) or UNASSIGNED

    tracked = []
    for wanted in cash_ledger_accounts or []:
        kind, row = setup.account(wanted)
        if kind == "ledger":
            tracked.append(row)

    for stem, sign in (("receipt", 1), ("payment", -1)):
        for row in await _cash_lines(client, stem):
            amount = sign * _api_money(row.get("amount"))
            due[whose(row.get("bankOrCashAccount"))] -= amount
            due[label(row.get("division"))] += amount
            if any(_is(a, row.get("account")) for a in tracked):
                cash[label(row.get("division"))] -= amount
    for row in await _transfers(client):
        amount = _api_money(row.get("amount"))
        due[whose(row.get("paidFrom"))] += amount
        due[whose(row.get("receivedIn"))] -= amount
    for row in await _journal_lines(client):
        amount = _api_money(row.get("debit")) - _api_money(row.get("credit"))
        due[label(row.get("division"))] -= amount
        if any(_is(a, row.get("account")) for a in tracked):
            cash[label(row.get("division"))] += amount

    rows = [
        {
            "division": name,
            "cash_held": str(cash[name]),
            "owed_by_other_divisions": str(due[name]),
            "cash_after_settling": str(cash[name] + due[name]),
        }
        for name in [*sorted(set(names.values())), UNASSIGNED]
        if name in names.values() or cash[name] or due[name]
    ]
    return {
        "divisions": rows,
        "cash_known": bool(tracked or setup.banks),
        "cash_ledger_accounts": [a["name"] for a in tracked],
        "note": "owed_by_other_divisions matches Manager's Interdivisional loan with the sign "
        "reversed; negative means this division owes. Built from receipts, payments, transfers "
        "and journal entries, so invoices and other records are not included. The full report is "
        "in Manager: Reports > Balance Sheet, one column per division.",
    }


# --- auditing journal entries --------------------------------------------------------


async def audit_divisions(
    client: ManagerClient,
    account_divisions: dict[str, str] | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict[str, Any]:
    """Find journal lines with no division, or the wrong one. Reads only."""
    setup = await Setup.load(client)
    owners = {
        setup.account(account)[1]["key"]: setup.division(division)["key"]
        for account, division in (account_divisions or cash_account_owners()).items()
    }
    accounts = {**SYSTEM_ACCOUNTS, **{a["key"]: a["name"] for a in [*setup.banks, *setup.ledger]}}
    divisions = {d["key"]: d["name"] for d in setup.divisions}
    first = parse_date(from_date, "from_date") if from_date else date.min
    last = parse_date(to_date, "to_date") if to_date else date.max
    entries: list[dict[str, Any]] = []
    crossing: list[dict[str, Any]] = []
    checked = 0
    for head in await _all(
        client, "/journal-entries", "journalEntries", "Date", "Reference", "Narration"
    ):
        when = parse_date(head.get("date"), "Journal entry")
        if not first <= when <= last:
            continue
        checked += 1
        form = await client.get(f"/journal-entry-form/{head['key']}")
        lines, problems = [], []
        net: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        for number, line in enumerate(form.get("Lines") or [], 1):
            key, division = line.get("Account"), line.get("Division")
            amount = _api_money(line.get("Debit")) - _api_money(line.get("Credit"))
            name = accounts.get(key, "(no account)")
            net[divisions.get(division, UNASSIGNED)] += amount
            lines.append(
                {
                    "line": number,
                    "account": name,
                    "division": divisions.get(division, UNASSIGNED),
                    "debit": str(amount) if amount > 0 else "",
                    "credit": str(-amount) if amount < 0 else "",
                }
            )
            if key in {b["key"] for b in setup.banks}:
                problems.append(f"Line {number}: {name} is a Bank and Cash Account, so Manager "
                                "put this line in Suspense.")
            if division not in divisions:
                problems.append(f"Line {number} ({name}) has no division.")
            elif key in owners and owners[key] != division:
                problems.append(
                    f"Line {number}: {name} belongs to {divisions[owners[key]]} but is marked "
                    f"{divisions[division]}."
                )
        entry = {
            "entry_key": head["key"],
            "date": str(when),
            "reference": head.get("reference") or "",
            "narration": head.get("narration") or "",
            "lines": lines,
        }
        if problems:
            entries.append({**entry, "problems": problems})
        elif any(net.values()):
            entry["divisions_out_of_balance"] = {k: str(v) for k, v in net.items() if v}
            crossing.append(entry)
    return {
        "journal_entries_checked": checked,
        "status": "problems_found" if entries else "clean",
        "entries_with_problems": entries,
        "entries_crossing_divisions": crossing,
        "note": "Crossing divisions is not an error: one division's account paid or received for "
        "another. Settling transfers are listed too. Only journal entries are checked.",
    }


async def set_journal_divisions(
    client: ManagerClient, policy: WritePolicy, entry_key: str, divisions: dict[str, str]
) -> dict[str, Any]:
    """Change only the divisions on one journal entry. Amounts and accounts are untouched."""
    if "ledger" not in policy.effective_write_scopes:
        raise WritesDeniedError("This requires 'ledger' in MANAGER_MCP_WRITE_SCOPES.")
    if not divisions:
        raise ValueError("divisions must map line numbers to division names.")
    setup = await Setup.load(client)
    path = f"/journal-entry-form/{entry_key}"
    before = await client.get(path)
    after = json.loads(json.dumps(before))
    for number, wanted in divisions.items():
        index = int(number) - 1
        if not 0 <= index < len(after.get("Lines") or []):
            raise ValueError(f"This journal entry has no line {number}.")
        after["Lines"][index]["Division"] = setup.division(wanted)["key"]
    await client.put(path, json=after)
    saved = await client.get(path)
    return {
        "status": "ok" if saved == after else "differences_found",
        "entry_key": entry_key,
        "changed_lines": {str(k): v for k, v in divisions.items()},
        "previous_divisions": {
            str(k): next(
                (
                    d["name"]
                    for d in setup.divisions
                    if d["key"] == before["Lines"][int(k) - 1].get("Division")
                ),
                UNASSIGNED,
            )
            for k in divisions
        },
    }


# --- output --------------------------------------------------------------------------


def _public(plan: dict) -> dict[str, Any]:
    """JSON-safe draft for the person to review."""
    rows = []
    for item in plan["items"]:
        row: dict[str, Any] = {
            "number": item["number"],
            "date": str(item["date"]),
            "amount": str(item["amount"]),
            "description": item["description"],
            "status": item["status"],
            "will_be_a": item["record"],
            "reference": item["reference"],
            "lines": [
                {
                    "account": s["account"],
                    "division": s["division"] or UNASSIGNED,
                    "amount": str(s["amount"]),
                }
                for s in item["splits"]
            ],
        }
        if item["status"] == "covered":
            row = {k: row[k] for k in ("number", "date", "amount", "description", "status")}
        if item["questions"]:
            row["questions"] = item["questions"]
        if item["existing"]:
            row["already_in_manager"] = {k: str(v) for k, v in item["existing"].items()}
        rows.append(row)
    return {
        "account": plan["account"],
        "home_division": plan["home_division"],
        "period": f"{plan['period_start']} to {plan['period_end']}",
        "opening_balance": str(plan["opening_balance"]),
        "closing_balance": str(plan["closing_balance"]),
        "manager_balance_after_posting": str(plan["manager_closing_after"]),
        "counts": dict(Counter(i["status"] for i in plan["items"])),
        "blockers": plan["blockers"],
        "warnings": plan["warnings"],
        "division_mismatches": [
            {k: str(v) for k, v in m.items()} for m in plan["division_mismatches"]
        ],
        "to_settle": [{k: str(v) for k, v in o.items()} for o in plan["to_settle"]],
        "transactions": rows,
    }


def _table(head: list[str], rows: list[list[Any]]) -> list[str]:
    def line(cells: list[Any]) -> str:
        clean = (str(c).replace("|", "\\|").replace("\n", " ") for c in cells)
        return "| " + " | ".join(clean) + " |"

    return [line(head), "|" + " --- |" * len(head), *(line(r) for r in rows), ""]


def _report(plan: dict, status: str, problems: list[str], balances: dict) -> str:
    out = [
        f"# Statement report: {plan['account']}",
        "",
        f"- **Period:** {plan['period_start']} to {plan['period_end']}",
        f"- **Division that owns the account:** {plan['home_division']}",
        f"- **Statement:** opens {plan['opening_balance']}, closes {plan['closing_balance']}",
        f"- **Manager closing balance:** {plan['manager_closing_now']}",
        "- **Check against Manager:** "
        + ("everything matches" if status == "matched" else "differences found"),
        "",
    ]
    if problems:
        out += ["## Problems", "", *(f"- {p}" for p in problems), ""]
    out += ["## Entries", ""]
    rows: list[list[Any]] = []
    for item in plan["items"]:
        sides = [(plan["account"], plan["home_division"], item["amount"])]
        if item["status"] == "covered":
            sides = [("Already in Manager before this import", "", item["amount"])]
        else:
            sides += [(s["account"], s["division"], -s["amount"]) for s in item["splits"]]
        for position, (account, division, amount) in enumerate(sides):
            first = position == 0
            rows.append(
                [
                    item["number"] if first else "",
                    item["date"] if first else "",
                    item["description"] if first else "",
                    account,
                    division or ("" if item["status"] == "covered" else UNASSIGNED),
                    amount if amount > 0 else "",
                    -amount if amount < 0 else "",
                    item["reference"] if first and item["status"] != "covered" else "",
                    ("confirmed" if item["status"] == "already_posted" else item["status"])
                    if first
                    else "",
                ]
            )
    out += _table(
        ["#", "Date", "Description", "Account", "Division", "Debit", "Credit", "Ref", "Status"],
        rows,
    )
    out += ["## Division mismatches", ""]
    if plan["division_mismatches"]:
        out += _table(
            ["#", "Date", "Amount", "Description", "What happened"],
            [
                [m["number"], m["date"], m["amount"], m["description"], m["note"]]
                for m in plan["division_mismatches"]
            ],
        )
        out += [f"- **{o['from']}** owes **{o['to']}** {o['amount']}" for o in plan["to_settle"]]
        out += ["", "These amounts are from this statement only. Transfers are not counted.", ""]
    else:
        out += ["None.", ""]
    out += ["## Division balances now", ""]
    if balances["cash_known"]:
        out += _table(
            ["Division", "Cash held", "Owed by other divisions", "Cash after settling"],
            [list(r.values()) for r in balances["divisions"]],
        )
        counted = balances["cash_ledger_accounts"]
        if counted:
            out += [f"Accounts counted as cash: {', '.join(counted)}.", ""]
    else:
        out += _table(
            ["Division", "Owed by other divisions"],
            [[r["division"], r["owed_by_other_divisions"]] for r in balances["divisions"]],
        )
        out += [f"Cash is not shown because {CASH_ACCOUNTS_ENV} is not set.", ""]
    out += [
        "These are today's balances in Manager, not balances at the statement date. "
        "A negative owed figure means that division owes the money.",
        "",
        balances["note"],
        "",
    ]
    return "\n".join(out)
