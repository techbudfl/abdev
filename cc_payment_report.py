#!/usr/bin/env python3
"""
Credit Card Payment Report for Actual Budget - v4.0

This tool generates a report showing:
1. Monitored tags (#hashtags) found in transaction notes
2. Monitored payees that have received payments
3. Credit card accounts that have received payments

NEW in v4.0: Monitor #hashtags in transaction notes (MONITORED_TAGS in config).
             Only actual transactions are searched, not scheduled ones.
             The tag section is now displayed first, followed by monitored
             payees, then credit cards.
NEW in v3.3: Credit card accounts on autopay that are missing a payment are now
             listed in their own "AUTOPAY — OUTSIDE WINDOW" section, instead of
             being shown inline with an "(autopay)" suffix.
NEW in v3.2: Accounts tagged '#autopay' in their notes are detected via the
             account notes field.
NEW in v3.0: Monitor specific payees (like Target, BMW Financing) for payments

Requirements:
- actualpy library (pip install actualpy)
- Access to an Actual Budget server
"""

from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass
import json
import re

from actual import Actual
from actual.queries import get_accounts


@dataclass
class PaymentInfo:
    """Information about a credit card payment"""
    date: int  # YYYYMMDD format
    amount: float
    notes: Optional[str] = None
    is_scheduled: bool = False


@dataclass
class AccountReport:
    """Report data for a single credit card account"""
    account_name: str
    has_payment: bool
    payment_info: Optional[PaymentInfo] = None
    is_autopay: bool = False  # NEW v3.2: account is tagged #autopay in its notes


@dataclass  
class PayeeReport:
    """NEW v3.0: Report data for a monitored payee"""
    payee_name: str
    has_payment: bool
    payment_info: Optional[PaymentInfo] = None


@dataclass
class TagReport:
    """NEW v4.0: Report data for a monitored #hashtag"""
    tag: str
    has_payment: bool
    payment_info: Optional[PaymentInfo] = None
    account_name: Optional[str] = None  # account the tagged transaction is in
    payee_name: Optional[str] = None    # payee of the tagged transaction (v4.1)


def is_credit_card_account(account) -> bool:
    """Check if an account is a credit card (name starts with 💳)"""
    return account.name and account.name.startswith('💳')


def is_autopay_account(account) -> bool:
    """
    NEW v3.2: Check if an account is on autopay.

    Autopay accounts are tagged with '#autopay' in the account's notes field.
    Autopay payments are often scheduled more than two weeks out, so they can be
    inadvertently flagged as missing. This lets the report annotate such accounts
    with '(autopay)' so the missing flag can be interpreted accordingly.
    """
    notes = getattr(account, 'notes', None)
    if notes and isinstance(notes, str):
        return '#autopay' in notes.lower()
    return False


def date_to_int(date_obj: datetime) -> int:
    """Convert datetime to YYYYMMDD integer format used by Actual"""
    return int(date_obj.strftime('%Y%m%d'))


def int_to_date(date_int: int) -> datetime:
    """Convert YYYYMMDD integer to datetime"""
    date_str = str(date_int)
    return datetime.strptime(date_str, '%Y%m%d')


def find_payment_in_range(
    account, 
    session, 
    start_date_int: int, 
    end_date_int: int
) -> Optional[PaymentInfo]:
    """
    Find if a payment was made to this credit card account in the date range.
    A payment is a transfer where the payee's transfer_acct points to another account.
    
    This checks for COMPLETED payments (past or future-dated transactions).
    """
    from sqlalchemy import and_
    from actual.database import Transactions, Payees
    
    # Get all transactions for this account in the date range
    transactions = session.query(Transactions).filter(
        and_(
            Transactions.acct == account.id,
            Transactions.date >= start_date_int,
            Transactions.date <= end_date_int,
            Transactions.tombstone == 0,
            Transactions.is_parent == 0
        )
    ).all()
    
    # Check each transaction to see if it's a transfer (payment)
    for trans in transactions:
        if trans.payee_id:
            # Get the payee
            payee = session.query(Payees).filter(Payees.id == trans.payee_id).first()
            
            if payee and payee.transfer_acct:
                # This is a transfer!
                # For credit cards, a payment is when money comes IN (positive amount)
                # OR when the payee's transfer_acct is different from this account
                
                if payee.transfer_acct != account.id:
                    # This is a transfer FROM another account TO this one
                    # (or vice versa, but we only care about payments TO the CC)
                    
                    # Check if money came in (for CC, this means negative amount usually)
                    # But let's be smart: if this is a CC, payment reduces the balance
                    # In Actual, CC payments show as positive amounts
                    if trans.amount > 0:
                        return PaymentInfo(
                            date=trans.date,
                            amount=trans.amount / 100.0,  # Convert from cents
                            notes=trans.notes,
                            is_scheduled=False
                        )
    
    return None


def find_scheduled_payment_in_range(
    account,
    session,
    start_date_int: int,
    end_date_int: int,
    today_int: int
) -> Optional[PaymentInfo]:
    """
    Find if a payment is SCHEDULED for this credit card account in the date range.
    
    v2.0: Checks the Rules table for scheduled transactions.
    
    Scheduled transactions are stored as Rules with:
    - date condition (the scheduled date)
    - amount condition (in cents) 
    - acct condition (the credit card account)
    - link-schedule action
    
    Note: Ignores $0 amounts (these are reminders, not actual payments)
    """
    from actual.database import Rules
    
    # Get all rules (these include scheduled transactions)
    rules = session.query(Rules).filter(
        Rules.tombstone == 0
    ).all()
    
    for rule in rules:
        try:
            # Parse the rule conditions
            conditions = json.loads(rule.conditions) if rule.conditions else []
            
            # Extract relevant conditions
            rule_date = None
            rule_amount = None
            rule_acct = None
            
            for cond in conditions:
                field = cond.get('field')
                value = cond.get('value')
                
                if field == 'date':
                    # Date is stored as string like "2026-02-12"
                    if isinstance(value, str):
                        try:
                            rule_date = int(value.replace('-', ''))
                        except:
                            pass
                    elif isinstance(value, int):
                        rule_date = value
                        
                elif field == 'amount':
                    rule_amount = value
                    
                elif field == 'acct':
                    rule_acct = value
            
            # Check if this rule matches our criteria
            if (rule_acct == account.id and 
                rule_date is not None and
                rule_amount is not None and
                start_date_int <= rule_date <= end_date_int and
                rule_date > today_int and  # Only future scheduled payments
                rule_amount != 0):  # Ignore $0 reminders
                
                # Check if there's a link-schedule action (confirms it's a scheduled transaction)
                actions = json.loads(rule.actions) if rule.actions else []
                has_schedule = any(action.get('op') == 'link-schedule' for action in actions)
                
                if has_schedule and rule_amount > 0:  # Positive amount = payment TO credit card
                    # Extract notes if present
                    notes = None
                    for action in actions:
                        if action.get('op') == 'set' and action.get('field') == 'notes':
                            notes = action.get('value')
                    
                    return PaymentInfo(
                        date=rule_date,
                        amount=rule_amount / 100.0,  # Convert from cents
                        notes=notes,
                        is_scheduled=True
                    )
                    
        except Exception:
            # Skip rules that don't match the expected format
            continue
    
    return None


def find_payee_payment_in_range(
    payee_name: str,
    session,
    start_date_int: int,
    end_date_int: int
) -> Optional[PaymentInfo]:
    """
    NEW v3.0: Find if a payment was made to a specific payee in the date range.
    
    This looks for ANY transaction (from any account) to the specified payee.
    Negative amounts indicate money going OUT (payment being made).
    """
    from sqlalchemy import and_, or_
    from actual.database import Transactions, Payees
    
    # Find the payee by name (case-insensitive partial match)
    payees = session.query(Payees).filter(
        Payees.tombstone == 0
    ).all()
    
    matching_payee = None
    for p in payees:
        if p.name and payee_name.lower() in p.name.lower():
            matching_payee = p
            break
    
    if not matching_payee:
        return None
    
    # Find transactions to this payee in the date range
    transactions = session.query(Transactions).filter(
        and_(
            Transactions.payee_id == matching_payee.id,
            Transactions.date >= start_date_int,
            Transactions.date <= end_date_int,
            Transactions.amount < 0,  # Negative = money going out (payment)
            Transactions.tombstone == 0,
            Transactions.is_parent == 0
        )
    ).order_by(Transactions.date.desc()).all()
    
    if transactions:
        # Return the most recent payment
        trans = transactions[0]
        return PaymentInfo(
            date=trans.date,
            amount=abs(trans.amount / 100.0),  # Make positive for display
            notes=trans.notes,
            is_scheduled=False
        )
    
    return None


def find_scheduled_payee_payment_in_range(
    payee_name: str,
    session,
    start_date_int: int,
    end_date_int: int,
    today_int: int
) -> Optional[PaymentInfo]:
    """
    NEW v3.0: Find if a payment is SCHEDULED to a specific payee.
    
    Looks in the Rules table for scheduled transactions to this payee.
    """
    from actual.database import Rules, Payees
    
    # Find the payee by name
    payees = session.query(Payees).filter(
        Payees.tombstone == 0
    ).all()
    
    matching_payee = None
    for p in payees:
        if p.name and payee_name.lower() in p.name.lower():
            matching_payee = p
            break
    
    if not matching_payee:
        return None
    
    # Get all rules
    rules = session.query(Rules).filter(
        Rules.tombstone == 0
    ).all()
    
    for rule in rules:
        try:
            conditions = json.loads(rule.conditions) if rule.conditions else []
            
            rule_date = None
            rule_amount = None
            rule_description = None
            
            for cond in conditions:
                field = cond.get('field')
                value = cond.get('value')
                
                if field == 'date':
                    if isinstance(value, str):
                        try:
                            rule_date = int(value.replace('-', ''))
                        except:
                            pass
                    elif isinstance(value, int):
                        rule_date = value
                        
                elif field == 'amount':
                    rule_amount = value
                    
                elif field == 'description':
                    rule_description = value
            
            # Check if this rule matches the payee and date range
            if (rule_description == matching_payee.id and
                rule_date is not None and
                rule_amount is not None and
                start_date_int <= rule_date <= end_date_int and
                rule_date > today_int and
                rule_amount != 0):
                
                actions = json.loads(rule.actions) if rule.actions else []
                has_schedule = any(action.get('op') == 'link-schedule' for action in actions)
                
                if has_schedule and rule_amount < 0:  # Negative = payment out
                    notes = None
                    for action in actions:
                        if action.get('op') == 'set' and action.get('field') == 'notes':
                            notes = action.get('value')
                    
                    return PaymentInfo(
                        date=rule_date,
                        amount=abs(rule_amount / 100.0),
                        notes=notes,
                        is_scheduled=True
                    )
                    
        except Exception:
            continue
    
    return None


def normalize_tag(tag: str) -> str:
    """NEW v4.0: Ensure a configured tag starts with '#' (so 'bmw' and '#bmw' both work)"""
    tag = tag.strip()
    if not tag.startswith('#'):
        tag = '#' + tag
    return tag


def notes_contain_tag(notes, tag: str) -> bool:
    """
    NEW v4.0: Check whether a notes string contains the given #tag.

    Case-insensitive, whole-tag match: '#bmw' matches 'paid #BMW today' but not
    '#bmwloan'.
    """
    if not notes or not isinstance(notes, str):
        return False
    pattern = r'(?<!\w)' + re.escape(tag) + r'(?!\w)'
    return re.search(pattern, notes, re.IGNORECASE) is not None


def find_tagged_payment_in_range(
    tag: str,
    session,
    start_date_int: int,
    end_date_int: int,
    account_lookup: Dict[str, str]
) -> Optional[Tuple[PaymentInfo, str, Optional[str]]]:
    """
    NEW v4.0: Find a transaction (completed or future-dated) whose notes contain
    the tag, within the date range. Only the Transactions table is searched;
    scheduled transactions (Rules table) are intentionally ignored.

    - $0 transactions are ignored (treated as reminders).
    - If both sides of a transfer carry the tag, the outgoing (negative) side is
      preferred. Otherwise the most recent match is returned.

    Returns (PaymentInfo, account_name, payee_name) or None.
    For a transfer, payee_name is "Transfer: <other account>".
    """
    from sqlalchemy import and_
    from actual.database import Transactions, Payees

    transactions = session.query(Transactions).filter(
        and_(
            Transactions.date >= start_date_int,
            Transactions.date <= end_date_int,
            Transactions.tombstone == 0,
            Transactions.notes.isnot(None),
            Transactions.amount != 0
        )
    ).order_by(Transactions.date.desc()).all()

    matches = [t for t in transactions if notes_contain_tag(t.notes, tag)]
    if not matches:
        return None

    outgoing = [t for t in matches if t.amount is not None and t.amount < 0]
    trans = (outgoing or matches)[0]

    info = PaymentInfo(
        date=trans.date,
        amount=abs(trans.amount / 100.0),
        notes=trans.notes,
        is_scheduled=False
    )

    # v4.1: look up the payee. Transfer payees have no normal name; they point
    # at the other account via transfer_acct.
    payee_name = None
    if trans.payee_id:
        payee = session.query(Payees).filter(Payees.id == trans.payee_id).first()
        if payee:
            if payee.transfer_acct:
                other = account_lookup.get(payee.transfer_acct, "Unknown account")
                payee_name = f"Transfer: {other}"
            elif payee.name:
                payee_name = payee.name

    return info, account_lookup.get(trans.acct, "Unknown account"), payee_name


def generate_report(
    base_url: str,
    password: str,
    file: str,
    monitored_payees: Optional[List[str]] = None,
    encryption_password: Optional[str] = None,
    data_dir: Optional[str] = None,
    cert: Optional[str] = None,
    monitored_tags: Optional[List[str]] = None
) -> Dict[str, List]:
    """
    Generate the payment report.
    
    v3.0: Returns both credit card payments AND monitored payee payments
    v4.0: Also returns monitored #tag results
    
    Returns a dict with these keys:
    - 'tag_missing': list of tags with no matching transaction (NEW v4.0)
    - 'tag_passed': list of tags with a matching transaction (NEW v4.0)
    - 'cc_missing': list of credit cards without payments (not on autopay)
    - 'cc_autopay_missing': list of credit cards without payments but on autopay (NEW v3.3)
    - 'cc_passed': list of credit cards with payments
    - 'payee_missing': list of payees without payments (NEW v3.0)
    - 'payee_passed': list of payees with payments (NEW v3.0)
    """
    # Calculate date range: +/- 2 weeks from today
    today = datetime.now()
    start_date = today - timedelta(weeks=2)
    end_date = today + timedelta(weeks=2)
    
    # Convert to YYYYMMDD integer format
    start_date_int = date_to_int(start_date)
    end_date_int = date_to_int(end_date)
    today_int = date_to_int(today)
    
    print(f"🔍 Checking for payments between {start_date.date()} and {end_date.date()}")
    print(f"📅 Report run date: {today.date()}\n")
    
    with Actual(
        base_url=base_url,
        password=password,
        file=file,
        encryption_password=encryption_password,
        data_dir=data_dir,
        cert=cert
    ) as actual:
        accounts = get_accounts(actual.session)
        account_lookup = {acc.id: acc.name for acc in accounts}
        
        # === NEW v4.0: MONITORED TAG LOGIC ===
        tag_missing = []
        tag_found = []
        
        if monitored_tags:
            print(f"🏷️  Checking {len(monitored_tags)} monitored tag(s)")
            
            for raw_tag in monitored_tags:
                tag = normalize_tag(raw_tag)
                
                # Transactions table only -- scheduled transactions are intentionally
                # not considered for hashtags.
                match = find_tagged_payment_in_range(
                    tag,
                    actual.session,
                    start_date_int,
                    end_date_int,
                    account_lookup
                )
                
                if match:
                    info, account_name, payee_name = match
                    tag_found.append(TagReport(
                        tag=tag,
                        has_payment=True,
                        payment_info=info,
                        account_name=account_name,
                        payee_name=payee_name
                    ))
                else:
                    tag_missing.append(TagReport(tag=tag, has_payment=False))
        
        # === CREDIT CARD LOGIC (v1.x/v2.x) ===
        credit_cards = [acc for acc in accounts if is_credit_card_account(acc)]
        
        print(f"💳 Found {len(credit_cards)} credit card accounts")
        
        cc_missing_payments = []
        cc_autopay_missing_payments = []  # NEW v3.3: missing but on autopay
        cc_has_payments = []
        
        for account in credit_cards:
            payment = find_payment_in_range(
                account, 
                actual.session, 
                start_date_int, 
                end_date_int
            )
            
            if not payment:
                payment = find_scheduled_payment_in_range(
                    account,
                    actual.session,
                    start_date_int,
                    end_date_int,
                    today_int
                )
            
            report = AccountReport(
                account_name=account.name,
                has_payment=payment is not None,
                payment_info=payment
            )
            
            if payment:
                cc_has_payments.append(report)
            else:
                if account.balance_current is not None and account.balance_current != 0:
                    # NEW v3.3: route autopay accounts into their own section
                    if is_autopay_account(account):
                        report.is_autopay = True
                        cc_autopay_missing_payments.append(report)
                    else:
                        cc_missing_payments.append(report)
        
        # === NEW v3.0: MONITORED PAYEE LOGIC ===
        payee_missing_payments = []
        payee_has_payments = []
        
        if monitored_payees:
            print(f"👤 Checking {len(monitored_payees)} monitored payee(s)")
            
            for payee_name in monitored_payees:
                payment = find_payee_payment_in_range(
                    payee_name,
                    actual.session,
                    start_date_int,
                    end_date_int
                )
                
                if not payment:
                    payment = find_scheduled_payee_payment_in_range(
                        payee_name,
                        actual.session,
                        start_date_int,
                        end_date_int,
                        today_int
                    )
                
                report = PayeeReport(
                    payee_name=payee_name,
                    has_payment=payment is not None,
                    payment_info=payment
                )
                
                if payment:
                    payee_has_payments.append(report)
                else:
                    payee_missing_payments.append(report)
        
        print()  # Blank line before report
        
        return {
            'tag_missing': tag_missing,  # NEW v4.0
            'tag_passed': tag_found,     # NEW v4.0
            'cc_missing': cc_missing_payments,
            'cc_autopay_missing': cc_autopay_missing_payments,  # NEW v3.3
            'cc_passed': cc_has_payments,
            'payee_missing': payee_missing_payments,
            'payee_passed': payee_has_payments
        }


def _format_found_line(
    label: str,
    info: PaymentInfo,
    account_name: Optional[str] = None,
    payee_name: Optional[str] = None
) -> str:
    """
    Format one 'found' line:
      label | date | $amount (scheduled) [| payee] [| account] [| notes]
    """
    date_str = int_to_date(info.date).strftime('%Y-%m-%d')
    scheduled_marker = " (scheduled)" if info.is_scheduled else ""
    payee_str = f" | {payee_name}" if payee_name else ""
    account_str = f" | {account_name}" if account_name else ""
    notes_str = f" | {info.notes}" if info.notes else ""
    return f"  • {label} | {date_str} | ${info.amount:,.2f}{scheduled_marker}{payee_str}{account_str}{notes_str}"


def print_report(results: Dict[str, List]):
    """
    Print the report to console.

    v4.0 section order: monitored tags, monitored payees, credit cards.
    """
    print("=" * 80)
    print("PAYMENT REPORT")
    print("=" * 80)
    
    tag_missing = results.get('tag_missing', [])
    tag_passed = results.get('tag_passed', [])
    
    # === NEW v4.0: HASHTAG SECTION (first) ===
    # Informational only: lists configured hashtags found in the window.
    # Tags with no match are not reported as missing.
    if tag_missing or tag_passed:
        print("\n🏷️  HASHTAGS FOUND")
        print("-" * 80)
        
        if tag_passed:
            for report in tag_passed:
                print(_format_found_line(
                    report.tag, report.payment_info, report.account_name, report.payee_name
                ))
        else:
            print("  None in window")
        
        print()
    
    # === MONITORED PAYEE SECTION (second) ===
    if results['payee_missing'] or results['payee_passed']:
        print("\n👤 MONITORED PAYEE PAYMENTS")
        print("-" * 80)
        
        if results['payee_missing']:
            print("\n⚠️  MISSING PAYMENTS")
            for report in results['payee_missing']:
                print(f"  • {report.payee_name}")
        
        if results['payee_passed']:
            print("\n✅ PAYMENTS FOUND")
            for report in results['payee_passed']:
                print(_format_found_line(report.payee_name, report.payment_info))
        
        print()
    
    # === CREDIT CARD SECTION (third) ===
    print("\n💳 CREDIT CARD PAYMENTS")
    print("-" * 80)
    
    if results['cc_missing']:
        print("\n⚠️  MISSING PAYMENTS")
        for report in results['cc_missing']:
            print(f"  • {report.account_name}")
    
    # NEW v3.3: separate section for autopay accounts that are missing a payment
    if results['cc_autopay_missing']:
        print("\n🔁 AUTOPAY — OUTSIDE WINDOW")
        for report in results['cc_autopay_missing']:
            print(f"  • {report.account_name}")
    
    if results['cc_passed']:
        print("\n✅ PAYMENTS FOUND")
        for report in results['cc_passed']:
            print(_format_found_line(report.account_name, report.payment_info))
    
    if not results['cc_missing'] and not results['cc_autopay_missing'] and not results['cc_passed']:
        print("  No credit card accounts to report")
    
    print("\n" + "=" * 80)


def main():
    """
    Main entry point for the script.
    
    Configuration can be done here or via environment variables.
    """
    # TODO: Configure these settings for your Actual Budget server
    config = {
        'base_url': 'http://localhost:5006',  # Your Actual server URL
        'password': 'your_password',           # Server password
        'file': 'My Budget',                   # Budget file name or ID
        'monitored_payees': ['Target', 'BMW Financing'],  # NEW v3.0
        'monitored_tags': ['#example'],        # NEW v4.0
        'encryption_password': None,           # Optional: encryption password
        'data_dir': None,                      # Optional: data directory
        'cert': True,                          # True/False/path -- not None
    }
    
    try:
        results = generate_report(**config)
        print_report(results)
    except Exception as e:
        print(f"❌ Error generating report: {e}")
        raise


if __name__ == '__main__':
    main()
