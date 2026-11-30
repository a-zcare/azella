"""Bounded source previews. HTTPS hosts are explicitly allowlisted and DNS is pinned per request."""
import http.client
import ipaddress
import os
import socket
import ssl
from html.parser import HTMLParser
from urllib.parse import urlsplit
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from azella.studio.domain import MAX_ROWS, strings, text

MAX_SOURCE = 2 * 1024 * 1024


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.parts=[];self.hidden=0;self.in_title=False;self.title='';self.description=''
    def handle_starttag(self, tag, attrs):
        attrs=dict(attrs)
        if tag in ('script','style'):self.hidden+=1
        if tag=='title':self.in_title=True
        if tag=='meta' and (attrs.get('name','').lower()=='description' or attrs.get('property')=='og:description'):
            self.description=attrs.get('content','')[:10000]
        if tag=='meta' and attrs.get('property')=='og:title':self.title=attrs.get('content','')[:300]
    def handle_endtag(self,tag):
        if tag in ('script','style'):self.hidden=max(0,self.hidden-1)
        if tag=='title':self.in_title=False
    def handle_data(self,data):
        if not self.hidden:
            self.parts.append(data)
            if self.in_title and not self.title:self.title=data.strip()[:300]


def plain(value):
    parser=PlainHTML();parser.feed(str(value));return ' '.join(' '.join(parser.parts).split())[:10000]


def checked_target(url,allowed_hosts=None):
    parts=urlsplit(text(url,2000))
    allowed=set(allowed_hosts) if allowed_hosts is not None else {'www.youtube.com'}|{h.strip().lower() for h in os.getenv('STUDIO_IMPORT_ALLOWED_HOSTS','').split(',') if h.strip()}
    if parts.scheme!='https' or parts.username or parts.password or parts.port not in (None,443) or parts.fragment or parts.hostname not in allowed:
        raise ValueError('Нужна HTTPS ссылка на разрешённый источник. Добавь его домен в STUDIO_IMPORT_ALLOWED_HOSTS на сервере.')
    addresses=list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(parts.hostname,443,type=socket.SOCK_STREAM)))
    if not addresses or any((not ipaddress.ip_address(address).is_global or ipaddress.ip_address(address).is_multicast) for address in addresses):
        raise ValueError('Локальные и служебные сетевые адреса запрещены')
    return parts,addresses


def fetch(url):
    parts,addresses=checked_target(url)
    # The socket uses the already checked address. TLS verifies the original hostname.
    connection=http.client.HTTPSConnection(parts.hostname,timeout=12,context=ssl.create_default_context())
    try:
        raw=socket.create_connection((addresses[0],443),timeout=12)
        try:connection.sock=connection._context.wrap_socket(raw,server_hostname=parts.hostname)
        except BaseException:raw.close();raise
        connection.request('GET',parts.path+('?' + parts.query if parts.query else '') or '/',headers={'User-Agent':'AzellaStudio/1.0','Accept':'application/rss+xml,application/atom+xml,text/xml,text/html','Accept-Encoding':'identity'})
        response=connection.getresponse()
        if response.status!=200:raise ValueError('Источник не вернул документ. Перенаправления автоматически не выполняются.')
        content_type=response.getheader('Content-Type','').split(';')[0].lower()
        if content_type not in ('application/rss+xml','application/atom+xml','application/xml','text/xml','text/html'):
            raise ValueError('Поддерживаются RSS, Atom и HTML')
        body=response.read(MAX_SOURCE+1)
        if len(body)>MAX_SOURCE:raise ValueError('Документ источника: до 2 МБ')
        return body,content_type
    except (OSError,http.client.HTTPException) as exc:
        raise ValueError('Источник недоступен: '+type(exc).__name__) from None
    finally:connection.close()


def parse_source(body, content_type, url, kind='article'):
    kind=text(kind,64)
    def row(title,description,link):
        parts=urlsplit(link)
        if parts.scheme!='https' or not parts.hostname or parts.username or parts.password:return None
        return dict(kind=kind,title=title[:300],description=description[:10000],attributes={'url':link},tags=[],sources=[{'url':link,'provider':'source_import'},{'url':url,'provider':'source_feed'}] if link!=url else [{'url':url,'provider':'source_import'}])
    if content_type=='text/html':
        parser=PlainHTML();parser.feed(body.decode('utf-8',errors='replace'))
        value=row(parser.title,plain(parser.description),url)
        if not value or not value['title']:raise ValueError('Название страницы не найдено. Добавь запись вручную.')
        return [value]
    try:document=ElementTree.fromstring(body)
    except (ElementTree.ParseError,DefusedXmlException):raise ValueError('Некорректная или небезопасная XML-лента') from None
    def local(tag):return tag.rsplit('}',1)[-1]
    result=[]
    for entry in document.iter():
        if local(entry.tag) not in ('item','entry'):continue
        fields={local(child.tag):child for child in entry}
        title=plain(fields['title'].text or '') if 'title' in fields else ''
        link=''
        for child in entry:
            if local(child.tag)=='link' and child.get('rel','alternate')=='alternate':link=child.get('href') or child.text or '';break
        description=next((plain(''.join(fields[key].itertext())) for key in ('description','summary','content') if key in fields),'')
        value=row(title,description,link)
        if value and title:result.append(value)
        if len(result)>MAX_ROWS:raise ValueError('Лента содержит более 2000 записей')
    return result
