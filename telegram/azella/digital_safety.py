"""Explainable local warning signs. Never fetch URLs or contact an AI service."""
from dataclasses import dataclass
import ipaddress
import re
from urllib.parse import urlsplit

@dataclass(frozen=True)
class SafetyReport:
    signals: tuple[str, ...]
    urls: tuple[str, ...]

    @property
    def level(self) -> str:
        return 'HIGH' if len(self.signals) >= 3 else 'CAUTION' if self.signals else 'UNKNOWN'


PATTERNS = (
    ('credentials', r'парол|код.{0,25}(смс|sms)|seed phrase|password|one.time.code|verification code|parol|sms kod'),
    ('urgency', r'срочно|немедленно|заблокир|urgent|immediately|suspend|steidzami|bloķē'),
    ('money', r'перев[ео]д.{0,15}(ден|средств)|оплат|крипт|transfer|payment|crypto|pārskait|maksā'),
    ('reward', r'выигр|приз|подарок|lottery|prize|free gift|laimēj|balv'),
    ('remote', r'anydesk|teamviewer|удал[её]нн.{0,10}доступ|remote access|attālināt'),
)


def analyze(message: str) -> SafetyReport:
    if not isinstance(message, str) or not 1 <= len(message.strip()) <= 12000:
        raise ValueError('Message must contain 1–12000 characters')
    signals = [key for key, pattern in PATTERNS if re.search(pattern, message, re.I)]
    urls = tuple(dict.fromkeys(re.findall(r'https?://[^\s<>]+', message)))[:20]
    for url in urls:
        try:
            parsed = urlsplit(url.rstrip('.,)!'))
            host = parsed.hostname or ''
            if parsed.username or parsed.password:
                signals.append('url_credentials')
            if host.startswith('xn--') or '.xn--' in host or any(ord(c)>127 for c in host):
                signals.append('lookalike_domain')
            try:
                ipaddress.ip_address(host)
                signals.append('ip_address')
            except ValueError:
                pass
            if host in ('bit.ly', 'tinyurl.com', 't.me'):
                signals.append('hidden_destination')
            if parsed.scheme == 'http':
                signals.append('unencrypted_link')
        except ValueError:
            signals.append('malformed_link')
    return SafetyReport(tuple(dict.fromkeys(signals)), urls)


COPY = {
 'ru': {'title':'🛡 Проверка сообщения', 'unknown':'Явных признаков по локальным правилам не найдено. Это не подтверждает безопасность.',
        'note':'Это признаки риска, а не доказательство мошенничества. Ссылки не открывались; текст не отправлялся внешнему ИИ.',
        'next':'Не сообщай коды и пароли, не переводи деньги и не устанавливай удалённый доступ. Проверь запрос через официальный сайт или известный номер организации.',
        'credentials':'Запрашиваются пароль или код', 'urgency':'Создаётся срочность или угроза блокировки', 'money':'Упоминаются деньги или оплата', 'reward':'Обещается приз или подарок', 'remote':'Предлагается удалённый доступ', 'url_credentials':'В ссылке есть данные входа', 'lookalike_domain':'Домен может маскироваться под другой', 'ip_address':'Вместо домена указан IP', 'hidden_destination':'Ссылка скрывает конечное назначение', 'unencrypted_link':'Ссылка использует HTTP', 'malformed_link':'Некорректная ссылка'},
 'en': {'title':'🛡 Message check', 'unknown':'No obvious local warning signs found. This does not establish safety.', 'note':'Warning signs are not proof of fraud. No links were opened and no text was sent to an external AI.', 'next':'Do not share codes or passwords, send money or install remote access. Verify through an official website or a known organization phone number.', 'credentials':'Password or code requested','urgency':'Urgency or suspension threat','money':'Money or payment mentioned','reward':'Prize or gift promised','remote':'Remote access suggested','url_credentials':'Login data embedded in link','lookalike_domain':'Possible lookalike domain','ip_address':'IP address instead of domain','hidden_destination':'Link hides its destination','unencrypted_link':'HTTP link','malformed_link':'Malformed link'},
 'lv': {'title':'🛡 Ziņojuma pārbaude','unknown':'Vietējie noteikumi neatrada acīmredzamas pazīmes. Tas neapstiprina drošību.','note':'Riska pazīmes nav krāpšanas pierādījums. Saites netika atvērtas un teksts netika nosūtīts ārējam MI.','next':'Neizpaud kodus vai paroles, nepārskaiti naudu un neinstalē attālinātu piekļuvi. Pārbaudi pieprasījumu oficiālajā vietnē vai pa zināmu organizācijas tālruni.','credentials':'Tiek prasīta parole vai kods','urgency':'Steiga vai bloķēšanas draudi','money':'Minēta nauda vai maksājums','reward':'Solīta balva vai dāvana','remote':'Piedāvāta attālināta piekļuve','url_credentials':'Saitē ir pieteikšanās dati','lookalike_domain':'Iespējams maldinošs domēns','ip_address':'Domēna vietā IP adrese','hidden_destination':'Slēpts saites galamērķis','unencrypted_link':'HTTP saite','malformed_link':'Nekorekta saite'},
}


def render(report: SafetyReport, language: str = 'ru') -> str:
    c = COPY.get(language, COPY['ru'])
    details = '\n'.join('• '+c[key] for key in report.signals) or c['unknown']
    return f"{c['title']}\n\n{details}\n\n{c['note']}\n\n{c['next']}"
