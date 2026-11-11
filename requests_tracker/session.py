import copy
import logging
from datetime import datetime
from http.client import RemoteDisconnected
from http.cookiejar import CookieJar
from time import sleep
from urllib.parse import parse_qsl, urlsplit

import requests
from requests import PreparedRequest, Response, Request
from requests.cookies import RequestsCookieJar, create_cookie

from .headers import HeaderFactory, IHeaderFactory
from .request import RequestSessionContext, WebRequestType, HttpRequestEntry, NetworkHelper
from .storage import ICookieStorage

logger = logging.getLogger(__name__)


class IWebSession():

    def get(self, url: str, request_type: WebRequestType = WebRequestType.Document,
            params=None, headers=None) -> Response:
        pass

    def post(self, url: str, request_type: WebRequestType = WebRequestType.Document,
             data=None, headers=None) -> Response:
        pass

    # noinspection PyPropertyDefinition
    @property
    def cookies(self) -> CookieJar:
        pass

    # noinspection PyPropertyDefinition
    @property
    def request_session_context(self) -> RequestSessionContext:
        pass


class WebSession(IWebSession):
    _session: requests.Session
    _request_session_context: RequestSessionContext
    _header_factory: IHeaderFactory
    _retry_count: int
    _timeout: float

    def __init__(self,
                 session: requests.Session,
                 request_session_context: RequestSessionContext,
                 header_factory: IHeaderFactory,
                 retry_count: int = 0,
                 timeout: float = None):
        self._session = session
        self._request_session_context = request_session_context
        self._header_factory = header_factory
        self._retry_count = retry_count
        self._timeout = timeout

    @property
    def cookies(self) -> CookieJar:
        return self._session.cookies

    @property
    def request_session_context(self) -> RequestSessionContext:
        return self._request_session_context

    def _exec_request(self, request: requests.Request):
        session = self._session
        request_cookies = copy.deepcopy(session.cookies)

        prepared_req = session.prepare_request(request)

        response = None
        start_time = datetime.now()
        remaining_retries = self._retry_count
        should_retry = True
        while should_retry:
            try:
                arguments = {}
                if self._timeout is not None:
                    arguments['timeout'] = self._timeout
                response = session.send(prepared_req, **arguments)
                should_retry = False
            except (RemoteDisconnected, requests.ConnectionError) as ex:
                logger.warning(f"Connection Error ({ex}): Remaining_retries = {remaining_retries}")
                remaining_retries = remaining_retries - 1
                if remaining_retries >= 0:
                    logger.warning(f"Pausing briefly before retrying ...")
                    sleep(1)
                else:
                    raise ex

        response_time_ms = (datetime.now() - start_time).total_seconds() * 1000
        local_ip_address = NetworkHelper.get_local_ip_address()
        server_ip_address = NetworkHelper.get_remote_server_ip_address(prepared_req.url)

        logger.debug(f"Remote host ({server_ip_address}) responded in {response_time_ms:.3f} ms")

        arguments = {
            'request_cookies': request_cookies,
            'request': request,
            'start_time': start_time,
            'response_time_ms': response_time_ms,
            'local_ip_address': local_ip_address,
            'server_ip_address': server_ip_address
        }

        # A redirect is followed by a new request, which is not the one sent first: requests turns a POST answered by a
        # 301, 302 or 303 into a GET with no body. So each later hop is recorded from the request sent for it.
        for hop, hop_response in enumerate([*response.history, response]):
            arguments['response'] = hop_response
            if hop > 0:
                arguments['request'] = _as_sent(hop_response.request)
                arguments['request_cookies'] = _cookies_sent(hop_response.request, session.cookies)

            self._request_session_context.append(HttpRequestEntry(**arguments))

        return response

    def get(self, url: str, request_type: WebRequestType = WebRequestType.Document,
            params=None, headers=None) -> Response:
        logger.debug(f"GET: {url}")
        additional_headers = headers if headers is not None else {}

        if request_type == WebRequestType.XHR:
            merged_headers = self._header_factory.create_for_xhr_get(url, additional_headers)
        else:
            merged_headers = self._header_factory.create_for_doc_get(url, additional_headers)

        req = Request(method='GET', url=url, params=params, headers=merged_headers)
        return self._exec_request(req)

    def post(self, url: str, request_type: WebRequestType = WebRequestType.Document,
             data=None, headers=None) -> Response:
        logger.debug(f"POST: {url}")
        additional_headers = headers if headers is not None else {}
        if request_type == WebRequestType.XHR:
            merged_headers = self._header_factory.create_for_xhr_post(url, additional_headers, data)
        else:
            merged_headers = self._header_factory.create_for_form_post(url, additional_headers, data)

        req = Request(method='POST', url=url, data=data, headers=merged_headers)
        return self._exec_request(req)


def _as_sent(prepared: PreparedRequest) -> Request:
    """The request requests sent for a redirect hop, in the shape the recorder keeps: its method, address, query and
    headers, and its form fields when it has a form body. Its cookies are kept apart, as for the first request."""
    headers = {name: value for name, value in prepared.headers.items() if name.lower() != 'cookie'}
    body = prepared.body.decode('utf-8') if isinstance(prepared.body, bytes) else prepared.body
    is_form = headers.get('Content-Type', '').startswith('application/x-www-form-urlencoded')
    data = dict(parse_qsl(body, keep_blank_values=True)) if body and is_form else {}
    params = dict(parse_qsl(urlsplit(prepared.url).query, keep_blank_values=True))
    return Request(method=prepared.method, url=prepared.url, headers=headers, params=params, data=data)


def _cookies_sent(prepared: PreparedRequest, session_cookies: CookieJar) -> RequestsCookieJar:
    """The cookies a redirect hop carried, read from its Cookie header, each with its domain and path from the
    session's cookie of that name where there is one."""
    sent = RequestsCookieJar()
    host = urlsplit(prepared.url).hostname or ''
    for pair in filter(None, (prepared.headers.get('Cookie') or '').split('; ')):
        name, _, value = pair.partition('=')
        known = next((cookie for cookie in session_cookies
                      if cookie.name == name and _domain_matches(host, cookie.domain)), None)
        sent.set_cookie(create_cookie(name, value, domain=known.domain if known else host,
                                      path=known.path if known else '/', secure=bool(known and known.secure)))
    return sent


def _domain_matches(host: str, domain: str) -> bool:
    """Whether a cookie set for the domain goes to the host: the host is that domain, or one under it."""
    domain = domain.lstrip('.')
    return host == domain or host.endswith(f'.{domain}')


class WebSessionFactory:
    @staticmethod
    def create(
            cookie_storage: ICookieStorage,
            default_referer: str,
            sensitive_values: list,
            sensitive_params: list,
            retry_count: int = 0,
            timeout: float = None) -> IWebSession:
        requests_session = requests.Session()

        cookie_storage.load(requests_session)

        request_session_context = RequestSessionContext(
            default_referer=default_referer,
            sensitive_values=sensitive_values,
            sensitive_params=sensitive_params
        )

        header_factory = HeaderFactory.create(request_session_context)

        return WebSession(
            session=requests_session,
            request_session_context=request_session_context,
            header_factory=header_factory,
            retry_count=retry_count,
            timeout=timeout)
