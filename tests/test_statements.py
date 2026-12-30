"""Statement import against a small in-memory Manager (journal entry route)."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

import httpx
import pytest

from manager_mcp import statements as st
from manager_mcp.client import ManagerClient
from manager_mcp.scopes import WritePolicy, WritesDeniedError
from manager_mcp.task_tools import post_journal_entry

BASE = "http://example.test/api2"
LEDGER = {"yc": "Youth Checking", "ac": "Arts Checking", "don": "Donations", "sup": "Supplies"}
DIVISIONS = {"dy": "Youth", "da": "Arts"}
ASSETS = {"yc", "ac"}


def _money(value: Any) -> Any:
    return {"value": value, "currency": None} if value else None


class FakeManager:
    def __init__(self) -> None:
        self.entries: dict[str, dict] = {}
        self.banks: list[dict] = []
        self.fail_after: int | None = None

    def add(self, when: str, text: str, *lines: tuple, reference: str | None = None) -> str:
        key = f"j{len(self.entries) + 1}"
        self.entries[key] = {
            "Key": key,
            "Date": f"{when}T00:00:00",
            "Narration": text,
            "Reference": reference,
            "Lines": [
                {
                    "Account": account,
                    ("Debit" if amount > 0 else "Credit"): abs(amount),
                    **({"Division": division} if division else {}),
                }
                for account, division, amount in lines
            ],
        }
        return key

    def _rows(self, path: str) -> tuple[str, list]:
        if path == "/bank-and-cash-accounts":
            return "bankAndCashAccounts", self.banks
        if path == "/divisions":
            return "divisions", [{"key": k, "name": v} for k, v in DIVISIONS.items()]
        if path == "/chart-of-accounts":
            suspense = {"key": "11211c9e-0988-4d16-8bf2-fa39487123aa", "name": "Suspense"}
            rows = [{"key": k, "name": v, "code": None} for k, v in LEDGER.items()]
            return "chartOfAccounts", [suspense, *rows]
        heads = [
            {
                "key": e["Key"],
                "date": e["Date"][:10],
                "reference": e["Reference"],
                "narration": e["Narration"],
            }
            for e in self.entries.values()
        ]
        if path == "/journal-entries":
            return "journalEntries", heads
        if path == "/journal-entry-lines":
            return "journalEntryLines", [
                {
                    **head,
                    "account": LEDGER[line["Account"]],
                    "division": DIVISIONS.get(line.get("Division", "")),
                    "debit": _money(line.get("Debit")),
                    "credit": _money(line.get("Credit")),
                }
                for head, e in zip(heads, self.entries.values(), strict=True)
                for line in e["Lines"]
            ]
        return "", []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api2")
        if form := re.fullmatch(r"/(journal-entry|balance-sheet-account)-form(?:/(.+))?", path):
            key = form.group(2)
            if form.group(1) == "balance-sheet-account":
                return httpx.Response(200 if key in ASSETS else 404, json={})
            if request.method == "GET":
                return httpx.Response(200, json=self.entries[key])
            body = json.loads(request.content)
            if request.method == "PUT":
                self.entries[key] = body
                return httpx.Response(200, json=body)
            if self.fail_after is not None:
                if self.fail_after == 0:
                    raise httpx.ConnectError("Manager closed")
                self.fail_after -= 1
            key = f"j{len(self.entries) + 1}"
            self.entries[key] = {"Key": key, "Reference": None, **body}
            return httpx.Response(201, json=self.entries[key])
        items_key, rows = self._rows(path)
        skip = int(request.url.params.get("skip", 0))
        size = int(request.url.params.get("pageSize", 50))
        page = rows if path == "/chart-of-accounts" else rows[skip : skip + size]
        return httpx.Response(200, json={"totalRecords": len(rows), items_key: page})


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> FakeManager:
    monkeypatch.setenv(st.DRAFT_DIR_ENV, str(tmp_path))
    fake = FakeManager()
    fake.add("2026-10-31", "opening", ("yc", "dy", 1000), ("don", "dy", -1000))
    return fake


@pytest.fixture
def client(books: FakeManager) -> ManagerClient:
    http = httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(books))
    policy = WritePolicy(frozenset({"ledger"}), frozenset())
    return ManagerClient(BASE, "k", client=http, policy=policy)


def _statement() -> dict[str, Any]:
    def row(when: str, amount: str, text: str, account: str, division: str) -> dict:
        return {
            "date": when,
            "amount": amount,
            "description": text,
            "account": account,
            "division": division,
        }

    return {
        "account": "Youth Checking",
        "home_division": "Youth",
        "period_start": "2026-11-01",
        "period_end": "2026-11-30",
        "opening_balance": "1,000.00",
        "closing_balance": "1378.00",
        "transactions": [
            row("2026-11-02", "500.00", "Gift", "Donations", "Youth"),
            row("2026-11-10", "-120", "Paint", "Supplies", "Arts"),
            row("2026-11-15", "(1.00)", "Fee", "Supplies", "Youth"),
            row("2026-11-15", "(1.00)", "Fee", "Supplies", "Youth"),
        ],
    }


@pytest.mark.asyncio
async def test_draft_writes_nothing_then_post_matches(books, client) -> None:
    draft = await st.draft_statement(client, _statement())
    assert draft["status"] == "ready"
    assert len(books.entries) == 1
    assert draft["to_settle"] == [{"from": "Arts", "to": "Youth", "amount": "120.00"}]
    out = await st.post_statement(client, client.policy, draft["approval_code"])
    assert (out["status"], out["posted"], out["problems"]) == ("matched", 4, [])
    assert all(line.get("Division") for e in books.entries.values() for line in e["Lines"])
    assert "everything matches" in out["report_markdown"]


@pytest.mark.asyncio
async def test_unbalanced_statement_is_blocked(client) -> None:
    bad = {**_statement(), "closing_balance": "1387.00"}
    draft = await st.draft_statement(client, bad)
    assert draft["status"] == "blocked"
    assert "Off by 9.00" in draft["blockers"][0]
    assert "approval_code" not in draft


@pytest.mark.asyncio
async def test_second_run_posts_nothing(books, client) -> None:
    code = (await st.draft_statement(client, _statement()))["approval_code"]
    await st.post_statement(client, client.policy, code)
    count = len(books.entries)
    assert (await st.post_statement(client, client.policy, code))["status"] == "refused"
    edited = _statement()
    edited["transactions"][0]["description"] = "Gift from Smith"
    assert (await st.draft_statement(client, edited))["status"] == "nothing_to_post"
    assert len(books.entries) == count


@pytest.mark.asyncio
async def test_hand_entered_record_is_a_possible_duplicate(books, client) -> None:
    books.add("2026-11-12", "by hand", ("yc", "dy", -120), ("sup", "da", 120))
    statement = _statement()
    draft = await st.draft_statement(client, statement)
    assert draft["status"] == "blocked"
    assert draft["transactions"][1]["status"] == "possible_duplicate"
    statement["transactions"][1]["duplicate"] = "skip"
    code = (await st.draft_statement(client, statement))["approval_code"]
    out = await st.post_statement(client, client.policy, code)
    assert (out["status"], out["posted"]) == ("matched", 3)


@pytest.mark.asyncio
async def test_failure_part_way_never_double_posts(books, client) -> None:
    code = (await st.draft_statement(client, _statement()))["approval_code"]
    books.fail_after = 2
    out = await st.post_statement(client, client.policy, code)
    assert (out["status"], out["posted"], out["not_posted"]) == ("stopped", 2, 2)
    books.fail_after = None
    draft = await st.draft_statement(client, _statement())
    assert draft["counts"] == {"already_posted": 2, "new": 2}
    out = await st.post_statement(client, client.policy, draft["approval_code"])
    assert out["status"] == "matched"
    assert len(books.entries) == 5


@pytest.mark.asyncio
async def test_post_refuses_when_manager_changed_after_approval(books, client) -> None:
    code = (await st.draft_statement(client, _statement()))["approval_code"]
    books.add("2026-11-02", "someone else", ("yc", "dy", 500), ("don", "dy", -500))
    assert (await st.post_statement(client, client.policy, code))["status"] == "refused"
    assert len(books.entries) == 2


@pytest.mark.asyncio
async def test_verify_reports_a_changed_division_and_a_stray_entry(books, client) -> None:
    code = (await st.draft_statement(client, _statement()))["approval_code"]
    await st.post_statement(client, client.policy, code)
    paint = next(e for e in books.entries.values() if e["Narration"] == "Paint")
    paint["Lines"][1]["Division"] = "dy"
    books.add("2026-11-20", "stray", ("yc", "dy", 9), ("don", "dy", -9))
    out = await st.verify_statement(client, code)
    assert out["status"] == "differences_found"
    text = " ".join(out["problems"])
    assert "Transaction 2" in text and "stray" in text and "Closing balance" in text


@pytest.mark.asyncio
async def test_missing_division_and_system_account_need_answers(client) -> None:
    statement = _statement()
    del statement["transactions"][0]["division"]
    statement["transactions"][1]["account"] = "Suspense"
    draft = await st.draft_statement(client, statement)
    assert [t["status"] for t in draft["transactions"][:2]] == ["needs_answer", "needs_answer"]


@pytest.mark.asyncio
async def test_splits_must_add_up(client) -> None:
    statement = _statement()
    statement["transactions"][1]["splits"] = [
        {"account": "Supplies", "division": "Youth", "amount": "-100"},
        {"account": "Supplies", "division": "Arts", "amount": "-10"},
    ]
    draft = await st.draft_statement(client, statement)
    assert "do not add up" in " ".join(draft["blockers"])


@pytest.mark.asyncio
async def test_post_requires_ledger_scope(client) -> None:
    code = (await st.draft_statement(client, _statement()))["approval_code"]
    with pytest.raises(WritesDeniedError, match="ledger"):
        await st.post_statement(client, WritePolicy(frozenset(), frozenset()), code)


@pytest.mark.asyncio
async def test_audit_finds_and_fixes_missing_division_only(books, client) -> None:
    key = books.add("2026-11-03", "no div", ("yc", None, 5), ("don", "dy", -5))
    books.add("2026-11-04", "crossing", ("yc", "dy", -7), ("sup", "da", 7))
    before = copy.deepcopy(books.entries[key])
    audit = await st.audit_divisions(client, {"Youth Checking": "Youth"})
    assert [e["entry_key"] for e in audit["entries_with_problems"]] == [key]
    assert audit["entries_crossing_divisions"][0]["narration"] == "crossing"
    fixed = await st.set_journal_divisions(client, client.policy, key, {"1": "Youth"})
    assert fixed["status"] == "ok"
    before["Lines"][0]["Division"] = "dy"
    assert books.entries[key] == before
    assert (await st.audit_divisions(client))["status"] == "clean"


@pytest.mark.asyncio
async def test_audit_flags_wrong_owner(client) -> None:
    audit = await st.audit_divisions(client, {"Youth Checking": "Arts"})
    assert "belongs to Arts but is marked Youth" in audit["entries_with_problems"][0]["problems"][0]


@pytest.mark.asyncio
async def test_balances_read_every_page(books, client) -> None:
    for _ in range(600):
        books.add("2026-11-01", "many", ("yc", "dy", 1), ("don", "dy", -1))
    out = await st.division_balances(client, ["Youth Checking"])
    youth = next(d for d in out["divisions"] if d["division"] == "Youth")
    assert youth["cash_held"] == "1600.00"


@pytest.mark.asyncio
async def test_journal_entry_naming_a_bank_account_is_refused(books, client) -> None:
    books.banks = [{"key": "b1", "name": "Real Bank", "code": None}]
    lines = [{"Account": "b1", "Debit": 1}, {"Account": "don", "Credit": 1}]
    with pytest.raises(ValueError, match="Suspense"):
        await post_journal_entry(client, client.policy, {"Date": "2026-11-01", "Lines": lines})


@pytest.mark.parametrize("bad", ["1.005", "abc", None, True, "NaN"])
def test_parse_money_rejects(bad: Any) -> None:
    with pytest.raises(ValueError):
        st.parse_money(bad, "x")


def test_draft_code_cannot_escape_the_folder() -> None:
    with pytest.raises(ValueError):
        st._load_draft("../../secret")


def _card() -> dict[str, Any]:
    """A card statement: opens owing 100, closes owing 60."""

    def buy(when: str, amount: str, **extra: Any) -> dict:
        supplies = {"account": "Supplies", "division": "Youth"}
        return {"date": when, "amount": amount, "description": "Buy", **supplies, **extra}

    return {
        "account": "Card",
        "home_division": "Youth",
        "period_start": "2026-10-24",
        "period_end": "2026-11-23",
        "opening_balance": "-100",
        "closing_balance": "-60",
        "transactions": [
            buy("2026-10-21", "-40", posted="2026-10-24"),
            buy("2026-11-05", "-20"),
            {**buy("2026-11-23", "100"), "account": "Youth Checking"},
        ],
    }


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch, books: FakeManager) -> FakeManager:
    monkeypatch.setitem(LEDGER, "cc", "Card")
    books.add("2026-10-10", "earlier buy", ("cc", "dy", -100), ("sup", "dy", 100))
    # The bank shows the card payment a day after the card does.
    books.add("2026-11-24", "card payment", ("yc", "dy", -100), ("cc", "dy", 100))
    return books


@pytest.mark.asyncio
async def test_card_late_billing_and_next_day_payment(card, client) -> None:
    draft = await st.draft_statement(client, _card())
    assert draft["status"] == "blocked"
    assert draft["draft_id"].startswith("d")
    assert "1 transaction(s) may already be in Manager: 3." in draft["blockers"][0]
    draft = await st.revise_draft(client, draft["draft_id"], skip_all_duplicates=True)
    assert (draft["status"], draft["warnings"]) == ("ready", [])
    out = await st.post_statement(client, client.policy, draft["approval_code"])
    assert (out["status"], out["posted"], out["problems"]) == ("matched", 2, [])
    late = next(e for e in card.entries.values() if e["Lines"][0].get("Credit") == 40)
    assert late["Date"] == "2026-10-21"


@pytest.mark.asyncio
async def test_earlier_purchase_without_posted_is_blocked(card, client) -> None:
    statement = _card()
    del statement["transactions"][0]["posted"]
    draft = await st.draft_statement(client, statement)
    assert "set posted to the billing date" in " ".join(draft["blockers"])


@pytest.mark.asyncio
async def test_blocked_draft_cannot_be_posted_or_have_amounts_changed(card, client) -> None:
    draft_id = (await st.draft_statement(client, _card()))["draft_id"]
    with pytest.raises(ValueError, match="blocked draft"):
        await st.post_statement(client, client.policy, draft_id)
    with pytest.raises(ValueError, match="cannot be changed"):
        await st.revise_draft(client, draft_id, {"1": {"amount": "-1"}})


@pytest.mark.asyncio
async def test_revise_answers_one_question(client) -> None:
    statement = _statement()
    del statement["transactions"][0]["division"]
    draft_id = (await st.draft_statement(client, statement))["draft_id"]
    draft = await st.revise_draft(client, draft_id, {"1": {"division": "Youth"}})
    assert draft["status"] == "ready"


@pytest.mark.asyncio
async def test_same_name_in_both_tabs(books, client) -> None:
    books.banks = [{"key": "b1", "name": "Youth Checking", "code": None, "actualBalance": None}]
    with pytest.raises(ValueError, match="key yc"):
        await st.draft_statement(client, _statement())
    code = (await st.draft_statement(client, {**_statement(), "account": "yc"}))["approval_code"]
    assert (await st.post_statement(client, client.policy, code))["status"] == "matched"


@pytest.mark.asyncio
async def test_cash_accounts_setting(monkeypatch, books, client) -> None:
    monkeypatch.setenv(st.CASH_ACCOUNTS_ENV, "Youth Checking = Youth; Arts Checking = Arts;")
    books.add("2026-10-31", "opening", ("ac", "da", 250), ("don", "da", -250))
    statement = _statement()
    del statement["home_division"]
    code = (await st.draft_statement(client, statement))["approval_code"]
    report = (await st.post_statement(client, client.policy, code))["report_markdown"]
    assert "| Youth | 1378.00 | 120.00 | 1498.00 |" in report
    assert "| Arts | 250.00 | -120.00 | 130.00 |" in report
    assert (await st.audit_divisions(client))["status"] == "clean"
    monkeypatch.setenv(st.CASH_ACCOUNTS_ENV, "Youth Checking")
    with pytest.raises(ValueError, match="Account = Division"):
        st.cash_account_owners()


@pytest.mark.asyncio
async def test_report_without_setting_shows_no_cash(monkeypatch, client) -> None:
    monkeypatch.delenv(st.CASH_ACCOUNTS_ENV, raising=False)
    code = (await st.draft_statement(client, _statement()))["approval_code"]
    report = (await st.post_statement(client, client.policy, code))["report_markdown"]
    assert "Cash held" not in report and "Cash is not shown" in report
