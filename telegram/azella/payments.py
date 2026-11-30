"""Offline financial ledger. This module never charges a payer or contacts a provider.

Amounts are integer minor units, separated by currency. Successful transactions
require either an explicitly reauthenticated owner or a trusted provider adapter.
"""
from datetime import datetime, timezone
import csv
import hashlib
import hmac
import io
import json
import re
import time
import uuid

from azella_core.catalog_storage import reading, transaction

DDL = '''
CREATE TABLE IF NOT EXISTS payment_intents(
 id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
 purpose TEXT NOT NULL CHECK(purpose IN ('subscription','donation')),
 subject_type TEXT NOT NULL CHECK(subject_type IN ('user','group')),
 subject_id INTEGER NOT NULL, amount INTEGER NOT NULL CHECK(amount>0),
 currency TEXT NOT NULL, terms TEXT NOT NULL DEFAULT '{}',
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','cancelled')),
 created REAL NOT NULL, confirmed REAL, provider TEXT, transaction_ref TEXT,
 UNIQUE(provider,transaction_ref));
CREATE INDEX IF NOT EXISTS payment_by_subject ON payment_intents(subject_type,subject_id,created);
CREATE INDEX IF NOT EXISTS payment_by_date ON payment_intents(created,status);
CREATE TABLE IF NOT EXISTS payment_events(
 provider TEXT NOT NULL, event_id TEXT NOT NULL, digest TEXT NOT NULL,
 intent_id TEXT NOT NULL REFERENCES payment_intents(id), created REAL NOT NULL,
 PRIMARY KEY(provider,event_id));
CREATE TABLE IF NOT EXISTS payment_audit(
 id INTEGER PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
 target TEXT NOT NULL, created REAL NOT NULL, details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payment_reauth_attempts(actor INTEGER NOT NULL,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS payment_reauth_window ON payment_reauth_attempts(actor,created);
CREATE TABLE IF NOT EXISTS financial_estimates(
 id INTEGER PRIMARY KEY, category TEXT NOT NULL CHECK(category IN ('infrastructure','ai','other')),
 amount INTEGER NOT NULL CHECK(amount>=0), currency TEXT NOT NULL,
 period_start REAL NOT NULL, period_end REAL NOT NULL, note TEXT NOT NULL,
 actor TEXT NOT NULL, created REAL NOT NULL,
 CHECK(period_end>period_start));
'''


def initialize(db):
    for statement in DDL.split(';'):
        if statement.strip():
            db.execute(statement)


def _text(value, label, length=160):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= length or any(ord(c) < 32 for c in value):
        raise ValueError('Некорректное значение: ' + label)
    return value.strip()


def _money(amount, currency):
    if type(amount) is not int or not 0 < amount <= 10**12:
        raise ValueError('Сумма: положительное целое число в минимальных единицах валюты')
    if not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
        raise ValueError('Нужен трёхбуквенный код валюты; разные валюты не суммируются')
    return amount, currency


def _subject(kind, ident):
    if kind not in ('user', 'group') or type(ident) is not int or not 0 < abs(ident) < 2**53 or (kind == 'user') != (ident > 0):
        raise ValueError('Некорректный пользователь или группа')


def _audit(db, actor, action, target, details):
    # A strict allowlist of caller-generated details: never store request bodies,
    # passwords, webhook signatures, provider secrets or payment instrument data.
    db.execute('INSERT INTO payment_audit(actor,action,target,created,details) VALUES(?,?,?,?,?)',
               (str(actor), action, str(target), time.time(), json.dumps(details, sort_keys=True)))


def create_intent(path, *, key, purpose, subject_type, subject_id, amount, currency, actor, terms=None):
    key = _text(key, 'ключ идемпотентности')
    if purpose not in ('subscription', 'donation'):
        raise ValueError('Неверное назначение платежа')
    _subject(subject_type, subject_id)
    _money(amount, currency)
    terms = terms or {}
    if not isinstance(terms, dict) or (purpose == 'donation' and terms):
        raise ValueError('У пожертвования нет условий подписки')
    raw = json.dumps(terms, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if len(raw) > 16000:
        raise ValueError('Слишком большие условия подписки')
    if purpose == 'subscription' and not terms:
        raise ValueError('Нужны зафиксированные условия подписки')
    with transaction(path) as db:
        initialize(db)
        previous = db.execute('SELECT * FROM payment_intents WHERE idempotency_key=?', (key,)).fetchone()
        if previous:
            expected = (purpose, subject_type, subject_id, amount, currency, raw)
            if tuple(previous[k] for k in ('purpose', 'subject_type', 'subject_id', 'amount', 'currency', 'terms')) != expected:
                raise ValueError('Ключ идемпотентности уже относится к другому платежу')
            return dict(previous)
        ident = uuid.uuid4().hex
        db.execute('''INSERT INTO payment_intents(id,idempotency_key,purpose,subject_type,subject_id,amount,currency,terms,created)
                      VALUES(?,?,?,?,?,?,?,?,?)''', (ident, key, purpose, subject_type, subject_id, amount, currency, raw, time.time()))
        _audit(db, actor, 'intent_created', ident, dict(purpose=purpose, amount=amount, currency=currency))
        return dict(db.execute('SELECT * FROM payment_intents WHERE id=?', (ident,)).fetchone())


def confirm(path, ident, *, actor, provider, reference, event_id=None, event_digest=None, apply_subscription=None):
    """Confirm trusted payment and apply its subscription in the SAME transaction.

    The HTTP adapter must authenticate/re-authenticate the actor before this call.
    Provider callbacks must verify signatures and amount/currency before calling.
    apply_subscription(db, intent) must use this connection, never commit/open one.
    A missing subscription adapter fails closed rather than recording false access.
    """
    provider = _text(provider, 'провайдер', 64)
    reference = _text(reference, 'номер транзакции')
    if event_id is not None:
        event_id = _text(event_id, 'событие')
        if not isinstance(event_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', event_digest):
            raise ValueError('Нужен SHA-256 проверенного события')
    with transaction(path) as db:
        initialize(db)
        row = db.execute('SELECT * FROM payment_intents WHERE id=?', (ident,)).fetchone()
        if not row:
            raise ValueError('Платёж не найден')
        if event_id is not None:
            old = db.execute('SELECT * FROM payment_events WHERE provider=? AND event_id=?', (provider, event_id)).fetchone()
            if old:
                if old['intent_id'] != ident or not hmac.compare_digest(old['digest'], event_digest) or (row['provider'], row['transaction_ref']) != (provider, reference):
                    raise ValueError('Конфликт повторного платёжного события')
                return dict(row)
        if row['status'] == 'confirmed':
            if (row['provider'], row['transaction_ref']) != (provider, reference):
                raise ValueError('Платёж уже подтверждён другой транзакцией')
        elif row['status'] != 'pending':
            raise ValueError('Этот платёж отменён')
        else:
            used = db.execute('SELECT id FROM payment_intents WHERE provider=? AND transaction_ref=?', (provider, reference)).fetchone()
            if used:
                raise ValueError('Транзакция уже использована')
            intent = dict(row)
            intent['terms'] = json.loads(intent['terms'])
            if intent['purpose'] == 'subscription':
                if apply_subscription is None:
                    raise ValueError('Адаптер платной подписки не настроен; подтверждение отменено')
                apply_subscription(db, intent)
            db.execute("UPDATE payment_intents SET status='confirmed',confirmed=?,provider=?,transaction_ref=? WHERE id=?",
                       (time.time(), provider, reference, ident))
            _audit(db, actor, 'payment_confirmed', ident, dict(provider=provider, reference=reference, amount=row['amount'], currency=row['currency']))
        if event_id is not None:
            db.execute('INSERT INTO payment_events VALUES(?,?,?,?,?)', (provider, event_id, event_digest, ident, time.time()))
        return dict(db.execute('SELECT * FROM payment_intents WHERE id=?', (ident,)).fetchone())


def cancel(path, ident, actor):
    with transaction(path) as db:
        initialize(db)
        if db.execute("UPDATE payment_intents SET status='cancelled' WHERE id=? AND status='pending'", (ident,)).rowcount:
            _audit(db, actor, 'intent_cancelled', ident, {})
            return True
        return False


def signature_valid(body, signature, secret):
    """HMAC utility for future adapters, never an automatic charge/confirmation.

    Each real adapter must enforce its provider's timestamp, replay and signature
    specification in addition to this helper. No generic public webhook is exposed.
    """
    if not isinstance(body, bytes) or not isinstance(secret, bytes) or len(secret) < 32 or not isinstance(signature, str):
        return False
    if not re.fullmatch(r'[0-9a-f]{64}', signature):
        return False
    return hmac.compare_digest(hmac.new(secret, body, hashlib.sha256).hexdigest(), signature)


def record_estimate(path, *, category, amount, currency, period_start, period_end, note, actor):
    if category not in ('infrastructure', 'ai', 'other'):
        raise ValueError('Неверный тип оценки расходов')
    if type(amount) is not int or amount < 0:
        raise ValueError('Оценка расходов должна быть неотрицательной')
    _money(max(amount, 1), currency)
    start, end = dates(period_start, period_end)
    if end <= start:
        raise ValueError('Неверный период')
    note = _text(note, 'описание оценки', 500)
    with transaction(path) as db:
        initialize(db)
        cur = db.execute('''INSERT INTO financial_estimates(category,amount,currency,period_start,period_end,note,actor,created)
                            VALUES(?,?,?,?,?,?,?,?)''', (category, amount, currency, start, end, note, str(actor), time.time()))
        _audit(db, actor, 'cost_estimate_recorded', cur.lastrowid, dict(category=category, amount=amount, currency=currency))
        return cur.lastrowid


def dates(start=None, end=None):
    def parsed(value, default):
        if value is None or value == '':
            return default
        if not isinstance(value, str):
            raise ValueError('Дата должна быть в ISO-формате с часовым поясом')
        try:
            dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                # Date-only filters are explicitly UTC, unlike ambiguous local datetimes.
                if len(value) == 10:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    raise ValueError()
            return dt.timestamp()
        except (ValueError, OverflowError):
            raise ValueError('Дата должна быть в ISO-формате с часовым поясом') from None
    left, right = parsed(start, 0), parsed(end, time.time() + 1)
    if right <= left:
        raise ValueError('Конец периода должен быть позже начала')
    return left, right


def report(path, *, start=None, end=None, offset=0, limit=100):
    left, right = dates(start, end)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('Некорректная страница')
    with transaction(path) as db:
        initialize(db)
        # Confirmation time determines actual revenue; creation time determines
        # pending intent activity. No FX conversion or currency aggregation.
        period = "CASE WHEN status='confirmed' THEN confirmed ELSE created END >= ? AND CASE WHEN status='confirmed' THEN confirmed ELSE created END < ?"
        rows = [dict(r) for r in db.execute('SELECT * FROM payment_intents WHERE ' + period + ' ORDER BY created DESC,id LIMIT ? OFFSET ?', (left, right, limit, offset))]
        totals = [dict(r) for r in db.execute('SELECT currency,purpose,status,sum(amount) AS amount,count(*) AS count FROM payment_intents WHERE ' + period + ' GROUP BY currency,purpose,status ORDER BY currency,purpose,status', (left, right))]
        estimates = [dict(r) for r in db.execute('SELECT * FROM financial_estimates WHERE period_start>=? AND period_end<=? ORDER BY period_start,id', (left, right))]
        by_subject = [dict(r) for r in db.execute("SELECT subject_type,subject_id,currency,purpose,sum(amount) AS amount FROM payment_intents WHERE status='confirmed' AND confirmed>=? AND confirmed<? GROUP BY subject_type,subject_id,currency,purpose ORDER BY currency,subject_type,subject_id", (left, right))]
        by_plan = [dict(r) for r in db.execute("SELECT json_extract(terms,'$.plan_id') AS plan_id,currency,sum(amount) AS amount,count(*) AS count FROM payment_intents WHERE purpose='subscription' AND status='confirmed' AND confirmed>=? AND confirmed<? GROUP BY json_extract(terms,'$.plan_id'),currency ORDER BY currency,plan_id", (left, right))]
        expired = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_subscriptions'").fetchone():
            expired = db.execute('SELECT count(*) FROM platform_subscriptions WHERE revoked=0 AND expires IS NOT NULL AND expires<=?', (time.time(),)).fetchone()[0]
        actual, estimated = {}, {}
        for r in totals:
            if r['status'] == 'confirmed':
                actual[r['currency']] = actual.get(r['currency'], 0) + r['amount']
        for r in estimates:
            estimated[r['currency']] = estimated.get(r['currency'], 0) + r['amount']
        profit = [dict(currency=c, confirmed_revenue=actual.get(c, 0), estimated_cost=estimated.get(c, 0), estimated_profit=actual.get(c, 0) - estimated.get(c, 0)) for c in sorted(set(actual) | set(estimated))]
        from azella.ai_accounting import report as ai_report
        ai_costs=ai_report(db,left,right)
        return dict(ai_cost_estimates=ai_costs,ai_cost_units='microusd',ai_cost_policy='token_price_estimates_separate_from_payments_and_manual_costs',rows=rows, totals=totals, estimates=estimates, by_subject=by_subject, by_plan=by_plan, expired_subscriptions=expired, profit_estimates=profit, start=left, end=right, offset=offset, has_more=len(rows) == limit,
                    provider_status='unconfigured', recurring_billing=False, units='integer_minor_units', date_interval='inclusive_start_exclusive_end', estimates_policy='only_estimates_fully_inside_period', actual_revenue_policy='confirmation_time')


def _csv_cell(value):
    value = str(value if value is not None else '')
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else value


def export_csv(path, *, start=None, end=None):
    """Bounded streaming pages, formula-safe fields; ledger only, no payer secrets."""
    output = io.StringIO(newline='')
    fields = ('id', 'purpose', 'subject_type', 'subject_id', 'amount', 'currency', 'status', 'created', 'confirmed', 'provider', 'transaction_ref')
    writer = csv.writer(output)
    writer.writerow(fields)
    left, right = dates(start, end)
    with transaction(path) as db:
        initialize(db)
    with reading(path) as db:
        cursor = db.execute("SELECT * FROM payment_intents WHERE CASE WHEN status='confirmed' THEN confirmed ELSE created END >= ? AND CASE WHEN status='confirmed' THEN confirmed ELSE created END < ? ORDER BY created DESC,id LIMIT 100001", (left, right))
        count = 0
        while True:
            rows = cursor.fetchmany(500)
            if not rows:
                break
            count += len(rows)
            if count > 100000:
                raise ValueError('Слишком большой экспорт: сузь период')
            for row in rows:
                writer.writerow([_csv_cell(row[k]) for k in fields])
    return output.getvalue()


def subscription_intent(path, *, key, subject_type, subject_id, plan_id, actor):
    """Snapshot an existing version of a paid plan; callers cannot alter its price."""
    from azella.platform_access import expiration
    if type(plan_id) is not int or plan_id <= 0:
        raise ValueError('Нужен тариф')
    with reading(path) as db:
        row = db.execute('SELECT id,version,document FROM platform_plans WHERE id=? AND archived=0', (plan_id,)).fetchone()
        if not row:
            raise ValueError('Активный тариф не найден')
        plan = json.loads(row['document'])
        expiration(plan.get('duration', 30), plan.get('unit', 'days'))
        snapshot = dict(plan_id=plan_id, plan_version=row['version'], plan=plan)
    return create_intent(path, key=key, purpose='subscription', subject_type=subject_type,
                         subject_id=subject_id, amount=plan.get('price_minor', 0), currency=plan.get('currency', 'EUR'), actor=actor, terms=snapshot)


def apply_paid_subscription(db, intent):
    """Atomic bridge for a validated, confirmed charge. Keeps agreed plan snapshot.

    Renewal starts at the current paid expiry for the same subject. Access remains
    controlled independently by allowlist, password and block policy.
    """
    from azella.platform_access import AccessEngine, expiration
    snapshot = intent['terms']
    plan = snapshot.get('plan')
    plan_id = snapshot.get('plan_id')
    if not isinstance(plan, dict) or type(plan_id) is not int or intent['amount'] != plan.get('price_minor') or intent['currency'] != plan.get('currency'):
        raise ValueError('Условия платежа не совпадают с тарифом')
    # A retired plan version remains valid for an already issued payment, provided
    # the immutable version record still exists. Never pull in edited/new terms.
    record = db.execute('SELECT version,document FROM platform_plans WHERE id=?', (plan_id,)).fetchone()
    if not record or record['version'] != snapshot.get('plan_version') or json.loads(record['document']) != plan:
        raise ValueError('Не удалось проверить согласованную версию тарифа')
    now = time.time()
    current = db.execute('''SELECT expires FROM platform_subscriptions WHERE kind=? AND subject=?
                            AND revoked=0 AND suspended=0 AND (expires IS NULL OR expires>?)
                            ORDER BY CASE WHEN expires IS NULL THEN 1 ELSE 0 END DESC,expires DESC LIMIT 1''',
                         (intent['subject_type'], intent['subject_id'], now)).fetchone()
    if current and current['expires'] is None:
        raise ValueError('Уже действует бессрочная подписка; требуется ручная проверка платежа')
    start = max(now, current['expires']) if current else now
    expires = expiration(plan.get('duration', 30), plan.get('unit', 'days'), start=start)
    terms = dict(plan, gift=False, payment_intent=intent['id'], plan_version=snapshot['plan_version'])
    ident = AccessEngine._grant(db, intent['subject_type'], intent['subject_id'], plan_id, terms, expires, False)
    # Queue renewals after all already agreed periods. New plan entitlements do
    # not replace a still-active agreement before its expiration.
    db.execute('UPDATE platform_subscriptions SET starts=? WHERE id=?', (start, ident))
    db.execute('INSERT INTO platform_audit(actor,action,target,outcome,created) VALUES(?,?,?,?,?)',
               ('payment:' + intent['id'], 'paid_subscription_granted', str(ident), 'ok', now))
    return ident



def reserve_reauthentication(path, actor):
    """Reserve a durable attempt before expensive hashing; survive process restart."""
    if type(actor) is not int or actor <= 0:
        raise ValueError('Неверный владелец')
    now = time.time()
    with transaction(path) as db:
        initialize(db)
        db.execute('DELETE FROM payment_reauth_attempts WHERE created<?', (now - 900,))
        if db.execute('SELECT count(*) FROM payment_reauth_attempts WHERE actor=?', (actor,)).fetchone()[0] >= 5:
            return False
        db.execute('INSERT INTO payment_reauth_attempts VALUES(?,?)', (actor, now))
        return True


def finish_reauthentication(path, actor, success):
    with transaction(path) as db:
        initialize(db)
        if success:
            db.execute('DELETE FROM payment_reauth_attempts WHERE actor=?', (actor,))
        _audit(db, actor, 'finance_reauthentication', str(actor), dict(outcome='ok' if success else 'denied'))
