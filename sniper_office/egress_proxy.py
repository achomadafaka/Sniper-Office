"""Host-side egress proxy for one Office v2 seat, on a Unix socket. Nothing it decrypts is logged.

Tool sandbox (`ca` given): TLS ends here. One HTTP/1.1 request per connection, Host and SNI must equal the CONNECT host,
and every request counts against the cap. A seat picks its own SNI on an opaque tunnel, so a tunnel cannot enforce a host wall.
Harness (`allow` given, no `ca`): opaque tunnel to model hosts only, ClientHello SNI must equal the CONNECT host."""
from collections import defaultdict,deque
from dataclasses import replace
import hashlib
from http.client import HTTPException, HTTPResponse
from io import BytesIO
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import threading
import time
from urllib.parse import urlsplit

from sniper_office import netguard,public_quote_pace as Q,search_broker as S

MAX_HEADER=8192
IDLE_S=120
MAX_CONNECTIONS=64
MAX_BODY=16*1024**2
MAX_READ_RESPONSE=128*1024
HOP=(b'connection',b'proxy-connection',b'keep-alive',b'te',b'upgrade',b'proxy-authorization')
_DNS_LABEL=re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def _load_denylist(path):
    with open(path,'rb') as source:raw=source.read()
    return json.loads(raw),hashlib.sha256(raw).hexdigest()


def load_denylist(path):
    doc,version=_load_denylist(path)
    return frozenset(doc['domains']),version


READ_ONLY_HEADERS=frozenset({b'host',b'accept',b'accept-language',b'accept-encoding',b'user-agent',b'range',b'if-none-match',b'if-modified-since',b'cache-control',b'pragma'})


def _read_only_hosts(doc):
    """Exact hosts a domain on the denylist still allows: GET and HEAD only, no credentials, tool sandbox only. Never a wildcard."""
    hosts=doc.get('read_only_host_exceptions',[])
    if not isinstance(hosts,list) or not all(isinstance(h,str) and h==h.lower() and not h.startswith(('.','*')) and h.count('.')>=2 for h in hosts):raise ValueError('read_only_hosts_invalid')
    return frozenset(hosts)


def load_read_only_hosts(path):
    doc,_=_load_denylist(path)
    return _read_only_hosts(doc)


def _valid_read_only_domain(domain):
    if not isinstance(domain,str) or len(domain)>253 or '.' not in domain:return False
    labels=domain.split('.')
    if labels[-1].isdigit() or not all(_DNS_LABEL.fullmatch(label) for label in labels):return False
    try:socket.inet_aton(domain)   # IPv4 also has abbreviated and hexadecimal forms.
    except OSError:return True
    return False


def load_tool_denylist(path):
    """Read both deny and read-only policy from the same version of the file."""
    doc,version=_load_denylist(path)
    domains=doc.get('read_only_domains',[])
    if not isinstance(domains,list) or not all(map(_valid_read_only_domain,domains)):
        raise ValueError('read_only_domains_invalid')
    return frozenset(doc['domains']),version,_read_only_hosts(doc),frozenset(domains)


def load_or_create_ca(directory,name):
    """Returns (ca_cert, ca_key). The key file is 0600 on the host and is never bound into a sandbox; only ca.pem is published."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import datetime
    key_path,cert_path=os.path.join(directory,'ca.key'),os.path.join(directory,'ca.pem')
    if os.path.exists(key_path):
        return (x509.load_pem_x509_certificate(open(cert_path,'rb').read()),
                serialization.load_pem_private_key(open(key_path,'rb').read(),None))
    os.makedirs(directory,mode=0o700,exist_ok=True)
    key=ec.generate_private_key(ec.SECP256R1())
    subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'office-seat-'+name)])
    now=datetime.datetime.now(datetime.timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(days=1))
          .not_valid_after(now+datetime.timedelta(days=365))
          .add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True)
          .add_extension(x509.KeyUsage(digital_signature=False,content_commitment=False,key_encipherment=False,data_encipherment=False,
                                       key_agreement=False,key_cert_sign=True,crl_sign=True,encipher_only=False,decipher_only=False),critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),critical=False).sign(key,hashes.SHA256()))
    fd=os.open(key_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as f:
        f.write(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    with open(cert_path,'wb') as f:f.write(cert.public_bytes(serialization.Encoding.PEM))
    return cert,key


def leaf_context(ca,host):
    """Server context for one host, signed by the seat CA."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import datetime
    ca_cert,ca_key=ca
    key=ec.generate_private_key(ec.SECP256R1())
    now=datetime.datetime.now(datetime.timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,host[:64])]))
          .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-datetime.timedelta(days=1)).not_valid_after(now+datetime.timedelta(days=7))
          .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]),critical=False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),critical=False)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),critical=False).sign(ca_key,hashes.SHA256()))
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_alpn_protocols(['http/1.1'])
    with tempfile.NamedTemporaryFile() as f:   # the ssl module only loads keys from a path; a throwaway leaf key, removed at once
        f.write(cert.public_bytes(serialization.Encoding.PEM)+key.private_bytes(
            serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        f.flush();context.load_cert_chain(f.name)
    return context


def client_hello_sni(data):
    """SNI from one TLS record, None when it is absent or the record is not a complete ClientHello."""
    try:
        if data[0]!=22 or data[5]!=1:return None
        at=43
        at+=1+data[at]
        at+=2+int.from_bytes(data[at:at+2],'big')
        at+=1+data[at]
        end=at+2+int.from_bytes(data[at:at+2],'big');at+=2
        if end>len(data):return None
        while at+4<=end:
            kind=int.from_bytes(data[at:at+2],'big');size=int.from_bytes(data[at+2:at+4],'big');at+=4
            if kind==0:
                if data[at+2]!=0:return None
                n=int.from_bytes(data[at+3:at+5],'big')
                return data[at+5:at+5+n].decode('ascii').lower().rstrip('.')
            at+=size
    except (IndexError,UnicodeDecodeError):pass
    return None


def parse_request(raw,host):
    """Strict request head check: returns (method, target, headers, length). Anything a downstream parser could read differently is refused."""
    if b'\n' in raw.replace(b'\r\n',b'') or b'\r' in raw.replace(b'\r\n',b''):raise netguard.Denied('request_framing')
    lines=raw.split(b'\r\n')
    parts=lines[0].split(b' ')
    if len(parts)!=3 or parts[2]!=b'HTTP/1.1' or not parts[1].startswith(b'/') or parts[0] in (b'CONNECT',b'TRACE'):
        raise netguard.Denied('request_denied')
    headers=[]
    for line in lines[1:]:
        name,sep,value=line.partition(b':')
        if not sep or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+",name):raise netguard.Denied('request_framing')
        headers.append((name.lower(),value.strip()))
    def only(name):
        found=[v for n,v in headers if n==name]
        if len(found)>1:raise netguard.Denied('request_framing')
        return found[0] if found else None
    authority=only(b'host')
    if authority is None or authority.lower().rstrip(b'.') not in (host.encode(),host.encode()+b':443'):raise netguard.Denied('denied_host_mismatch')
    if only(b'transfer-encoding') is not None or only(b'upgrade') is not None:raise netguard.Denied('denied_non_http')
    length=only(b'content-length') or b'0'
    if not length.isdigit() or int(length)>MAX_BODY:raise netguard.Denied('request_framing')
    return parts[0],parts[1],[(n,v) for n,v in headers if n not in HOP],int(length)


def on_list(host,domains):
    host=host.lower().rstrip('.')
    return any(host==d or host.endswith('.'+d) for d in domains)


def parse_connect(head):
    """Returns host, or raises Denied. Only port 443 passes netguard's https rule."""
    try:line=head.split(b'\r\n',1)[0].decode('ascii')
    except UnicodeDecodeError:raise netguard.Denied('request_denied') from None
    parts=line.split(' ')
    if len(parts)!=3 or parts[0]!='CONNECT' or not parts[1].endswith(':443'):raise netguard.Denied('request_denied')
    host=parts[1][:-4].lower().rstrip('.')
    if host.startswith('[') and host.endswith(']'):
        try:host=str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:raise netguard.Denied('request_denied') from None
    elif len(host)>253 or not all(_DNS_LABEL.fullmatch(label) for label in host.split('.')):
        raise netguard.Denied('request_denied')
    return host


class Proxy:
    """`allow` set means model-harness mode: only those domains. `deny` always applies first."""

    def __init__(self,path,*,peer_uid,deny,allow=None,ca=None,rate_per_min=120,log=None,clock=time.monotonic,
                 search_broker=None,read_only_hosts=frozenset(),read_only_domains=frozenset(),live_deny=frozenset(),
                 tunnel_idle_s=IDLE_S,quote_gate=None,read_gates=None):
        if (ca is None)==(allow is None):raise ValueError('egress_mode')
        self.path,self.peer_uid,self.allow,self.rate=path,peer_uid,allow,rate_per_min
        self.log,self.clock,self.ca=log,clock,ca
        self.search_broker=search_broker
        self.quote_gate=quote_gate
        self.read_gates=(read_gates or {}) if ca is not None else {}
        self.tunnel_idle_s=tunnel_idle_s
        self.read_only_hosts=read_only_hosts if ca is not None else frozenset()   # a tunnel cannot see the method
        self.read_only_domains=read_only_domains if ca is not None else frozenset()
        self.deny=deny
        if read_only_domains or live_deny:
            # An identical static root moves to read-only. Funded hosts stay denied, even at that root.
            static=frozenset(deny)
            hard_deny=(static-read_only_domains) if ca is not None else (static|read_only_domains)
            self.deny=frozenset(host.lower().rstrip('.') for host in hard_deny|live_deny)
        self.hits=defaultdict(deque);self.lock=threading.Lock();self.slots=threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.sock=None

    def decide(self,host,count=True):
        """None means allowed, else the typed refusal."""
        if on_list(host,self.deny) and not self._read_only(host):return 'denied_funded_lane'
        if self.allow is not None and not on_list(host,self.allow):return 'denied_not_allowed'
        if Q.applies(host) and (self.ca is None or self.quote_gate is None):return 'quote_pace_unavailable'
        if host in self.read_gates and self.read_gates[host] is None:return 'quote_pace_unavailable'
        if not count:return None
        if S.provider(host):
            refusal=self.search_broker.admit(host) if self.search_broker else 'search_config_unknown'
            if refusal:return refusal
        now=self.clock()
        with self.lock:
            q=self.hits[host.lower().rstrip('.')]
            while q and now-q[0]>=60:q.popleft()
            if len(q)>=self.rate:return 'denied_rate'
            q.append(now)
        return None

    def _read_only(self,host):
        host=host.lower().rstrip('.')
        if on_list(host,self.read_only_domains):
            return not on_list(host,self.deny)
        return host in self.read_only_hosts and host not in self.deny

    def _record(self,host,outcome,sent=0,received=0):
        if self.log is None:return
        line=json.dumps(dict(at=time.time(),host=host,outcome=outcome,sent=sent,received=received))+'\n'
        try:
            # strftime on the path gives one file per UTC day, so retention can drop whole days.
            with self.lock,open(time.strftime(self.log,time.gmtime()),'a') as f:f.write(line)
        except OSError:
            import logging
            logging.getLogger(__name__).exception('egress_log_failed path=%s',self.log)

    def _handle(self,client):
        host=None;upstream=None
        try:
            client.settimeout(IDLE_S)
            uid=client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12)
            if int.from_bytes(uid[4:8],'little')!=self.peer_uid:
                self._record(None,'denied_peer');return
            head=b''
            while b'\r\n\r\n' not in head:
                part=client.recv(1024)
                if not part or len(head)+len(part)>MAX_HEADER:raise netguard.Denied('request_denied')
                head+=part
            host=parse_connect(head)
            if self.ca is not None and (re.fullmatch(r'[0-9.]+',host) or ':' in host):
                raise netguard.Denied('denied_ip_literal')   # no name to bind TLS to
            refusal=self.decide(host,count=self.ca is None)   # with TLS ended here, requests count, not tunnels
            if refusal:raise netguard.Denied(refusal)
            # Resolve once here and dial that address: no second lookup, so no rebinding. The seat does its own TLS.
            target=replace(netguard.resolve('https://%s/'%(('[%s]'%host) if ':' in host else host)),tls=False)
            client.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
            if self.ca is not None:
                client=self._terminate(client,host)
                self._request(client,host,target)
                return
            if client_hello_sni(client.recv(16384,socket.MSG_PEEK))!=host:raise netguard.Denied('denied_sni_mismatch')
            upstream=netguard.connect(target,time.monotonic()+10)
            client.settimeout(self.tunnel_idle_s)
            upstream.settimeout(self.tunnel_idle_s)
            sent,received=self._pump(client,upstream)
            self._record(host,'ok',sent,received)
        except netguard.Denied as exc:
            self._refuse(client,host,str(exc))
        except (OSError,TimeoutError) as exc:
            self._refuse(client,host,'upstream_'+type(exc).__name__)
        finally:
            for s in (client,upstream):
                if s is not None:s.close()
            self.slots.release()

    def _terminate(self,client,host):
        seen=[]
        context=leaf_context(self.ca,host)
        context.sni_callback=lambda _s,name,_c:seen.append(name)
        tls=context.wrap_socket(client,server_side=True)
        if not seen or seen[0] is None or seen[0].lower().rstrip('.')!=host:
            self._record(host,'denied_sni_mismatch');tls.close()
            raise netguard.Denied('denied_sni_mismatch')
        return tls

    def _request(self,tls,host,target):
        """One request. Client bytes stop being read after the declared body, so nothing can be smuggled past the Host check."""
        raw=b''
        while b'\r\n\r\n' not in raw:
            part=tls.recv(4096)
            if not part or len(raw)+len(part)>MAX_HEADER*4:raise netguard.Denied('request_framing')
            raw+=part
        head,_,body=raw.partition(b'\r\n\r\n')
        method,path,headers,length=parse_request(head,host)
        bound=self.read_gates.get(host)
        read_only=bound is not None or self._read_only(host)
        domain_read_only=bound is not None or read_only and on_list(host,self.read_only_domains)
        if len(body)>length and not domain_read_only:raise netguard.Denied('request_framing')
        if read_only and (method not in (b'GET',b'HEAD') or length or body or any(n in (b'authorization',b'cookie') for n,_ in headers)):
            raise netguard.Denied('denied_read_only_host')
        if bound is not None and (method!=b'GET' or not bound.allow(path)):
            raise netguard.Denied('denied_read_only_host')
        if bound is not None and bound.destination is not None:
            permits=[value for name,value in headers if name==b'x-office-reader']
            if len(permits)!=1 or not bound.store.consume_reader(path,permits[0]):
                raise netguard.Denied('reader_permit_required')
            destination=bound.destination(path)
            if destination is None:raise netguard.Denied('url_denied')
            origin=urlsplit(destination).hostname
            if (on_list(origin,self.deny) or self._read_only(origin) or origin in self.read_gates
                    or Q.applies(origin) or S.provider(origin)):
                raise netguard.Denied('denied_funded_lane')
            netguard.resolve(destination)
        if read_only:
            # Naming two credential headers is not enough: a key can ride in any header. Only plain read headers go upstream; the rest are dropped.
            headers=[(n,v) for n,v in headers if n in READ_ONLY_HEADERS]
        if bound is not None:
            headers=[(n,v) for n,v in headers if n!=b'accept-encoding']+[(b'accept-encoding',b'identity')]
        refusal=self.decide(host)
        if refusal:raise netguard.Denied(refusal)
        slot=on_final=upstream=None
        final=None
        wire_started=False
        gate=bound.store if bound is not None else self.quote_gate if Q.applies(host) else None
        if gate is not None:
            slot=gate.reserve()
            if isinstance(slot,str):raise netguard.Denied(slot)
            def on_final(status,headers):
                nonlocal final
                final=(status,headers)
                if (bound is None or status==429 and bound.destination is None) and not gate.settle(slot,status,headers):
                    raise netguard.Denied('quote_pace_unavailable')
        try:
            upstream=netguard.connect(replace(target,tls=True),time.monotonic()+10)
            upstream.settimeout(IDLE_S)
            lines=[method+b' '+path+b' HTTP/1.1']+[n+b': '+v for n,v in headers]+[b'Connection: close',b'',b'']
            request=b'\r\n'.join(lines)
            if slot is not None:
                # A TLS write that raises may have written bytes. The first byte alone cannot complete a request.
                if upstream.send(request[:1])!=1:raise OSError('request_write_unavailable')
                wire_started=True
                request=request[1:]
            upstream.sendall(request)
            upstream.sendall(body);sent=len(body)
            while sent<length:
                part=tls.recv(min(65536,length-sent))
                if not part:raise netguard.Denied('request_framing')
                upstream.sendall(part);sent+=len(part)
            received=0
            header_deadline=time.monotonic()+30 if on_final is not None else None
            buffered=bytearray() if bound is not None else None
            for part in _response_parts(upstream,on_final=on_final,header_deadline=header_deadline):
                received+=len(part)
                if received>(MAX_BODY if buffered is None else MAX_READ_RESPONSE):
                    raise netguard.Denied('response_too_large')
                if buffered is None:tls.sendall(part)
                else:buffered.extend(part)
            if buffered is not None:
                status,headers=final
                if bound.destination is not None:
                    document=_json_reply(buffered)
                    data=document.get('data') if isinstance(document,dict) else None
                    origin_limited=isinstance(data,dict) and data.get('httpStatus') in (429,'429')
                    code=document.get('code') if isinstance(document,dict) else None
                    quota=not origin_limited and (status==429 or code in (429,'429','RateLimitTriggeredError'))
                    if not gate.settle(slot,429 if quota else 200,headers):raise netguard.Denied('quote_pace_unavailable')
                    if quota:raise netguard.Denied('quote_provider_stop')
                    if origin_limited:raise netguard.Denied('reader_origin_rate_limited')
                elif status!=429:
                    quota=_quota_reply(buffered,bound.expected_code if status==200 else None)
                    if not gate.settle(slot,429 if quota else status,headers):raise netguard.Denied('quote_pace_unavailable')
                    if quota:raise netguard.Denied('quote_provider_stop')
                tls.sendall(buffered)
            self._record(host,'read_only_ok' if domain_read_only else 'ok',sent,received)
        finally:
            try:
                if slot is not None and not wire_started and not gate.release_unsent(slot):
                    raise netguard.Denied('quote_pace_unavailable')
            finally:
                if upstream is not None:upstream.close()

    def _refuse(self,client,host,reason):
        self._record(host,reason)
        try:client.sendall(('HTTP/1.1 403 Forbidden\r\nX-Office-Refusal: %s\r\n\r\n'%reason).encode())
        except OSError:pass

    def _pump(self,a,b):
        counts=[0,0]
        def copy(src,dst,i):
            try:
                while True:
                    data=src.recv(65536)
                    if not data:break
                    dst.sendall(data);counts[i]+=len(data)
            except OSError:pass   # an idle timeout or reset ends this tunnel; the byte counts are still logged
            finally:
                try:dst.shutdown(socket.SHUT_WR)
                except OSError:pass
        other=threading.Thread(target=copy,args=(b,a,1),daemon=True);other.start()
        copy(a,b,0);other.join()
        return counts

    def start(self):
        if os.path.exists(self.path):os.unlink(self.path)
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.bind(self.path);os.chmod(self.path,0o660);self.sock.listen(64)
        import pwd
        try:
            os.chown(self.path,-1,pwd.getpwuid(self.peer_uid).pw_gid)
        except PermissionError:
            # User services may inherit the correct office group from the seat
            # directory but lack CAP_CHOWN. Keep the already-created 0660 socket.
            pass
        threading.Thread(target=self._serve,daemon=True).start()

    def _serve(self):
        while True:
            try:client,_=self.sock.accept()
            except OSError:return
            if not self.slots.acquire(blocking=False):
                client.close();self._record(None,'denied_capacity');continue
            threading.Thread(target=self._handle,args=(client,),daemon=True).start()

    def stop(self):
        if self.sock is not None:self.sock.close()


def _response_parts(upstream,*,on_final=None,header_deadline=None):
    """Reserve the proxy's response header namespace across informational and final responses."""
    pending = b''
    for _ in range(8):
        while b'\r\n\r\n' not in pending:
            if header_deadline is not None:
                remaining=header_deadline-time.monotonic()
                if remaining<=0:raise netguard.Denied('response_timeout')
                upstream.settimeout(remaining)
            part = upstream.recv(4096)
            if not part or len(pending) >= 4*MAX_HEADER:
                raise netguard.Denied('response_framing')
            pending += part
        head, _, pending = pending.partition(b'\r\n\r\n')
        if len(head) > 4*MAX_HEADER:
            raise netguard.Denied('response_framing')
        status, *headers = head.split(b'\r\n')
        match = re.fullmatch(rb'HTTP/1\.[01][ \t]([1-5][0-9]{2})(?:[ \t][^\r\n]*)?', status)
        if match is None or match[1] == b'101':
            raise netguard.Denied('response_framing')
        kept = [status]
        drop = False
        for header in headers:
            if b'\r' in header or b'\n' in header:
                raise netguard.Denied('response_framing')
            if not header.startswith((b' ', b'\t')):
                field, sep, _ = header.partition(b':')
                if not sep:
                    raise netguard.Denied('response_framing')
                drop = field.strip().lower().startswith(b'x-office-')
            if not drop:
                kept.append(header)
        final=not match[1].startswith(b'1')
        if final:
            if on_final is not None:on_final(int(match[1]),kept[1:])
            if header_deadline is not None:upstream.settimeout(IDLE_S)
        yield b'\r\n'.join(kept) + b'\r\n\r\n'
        if final:
            if pending:
                yield pending
            while part := upstream.recv(65536):
                yield part
            return
    raise netguard.Denied('response_framing')


_QUOTA_MESSAGE=re.compile(r'\b(?:rate limit(?:ed| exceeded)?|quota (?:exceeded|exhausted)|too many requests|'
                          r'(?:api call|request) limit (?:exceeded|reached))\b',re.I)


def _json_reply(raw):
    class Buffered:
        def makefile(self,_mode):
            return BytesIO(raw)

    try:
        with HTTPResponse(Buffered()) as response:
            response.begin()
            return json.loads(response.read(MAX_READ_RESPONSE))
    except (ValueError,HTTPException,RecursionError):
        return None


def _quota_reply(raw,expected_code=None):
    data=_json_reply(raw)
    if expected_code is not None:
        return not isinstance(data,dict) or type(data.get('code')) is not int or data['code']!=expected_code
    if not isinstance(data,dict):return False
    error=data.get('error')
    for row in (data,error):
        if not isinstance(row,dict):continue
        if row.get('code') in (429,'429',-32429,'-32429'):return True
        if row.get('code') in (0,1,200,'0','1','200'):continue
        for message in (row.get('message'),row.get('msg'),row.get('error')):
            if isinstance(message,str) and _QUOTA_MESSAGE.search(message[:512]):return True
    return False
