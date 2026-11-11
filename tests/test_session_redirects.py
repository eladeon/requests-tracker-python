"""Each hop of a redirect is recorded as the request that was actually sent for it.

requests follows a redirect by sending a new request: a POST answered by a 301, 302 or 303 becomes a GET with no body,
while a 307 or 308 repeats the POST and its body. Before this fix every hop was recorded with the first request's
method, body and headers, so a sign-in's redirect showed up as a second POST of the sign-in form.
"""
import pytest
import requests_mock

from requests_tracker.request import NetworkHelper
from requests_tracker.session import WebSessionFactory
from requests_tracker.storage import ICookieStorage

SITE = 'https://online.example.com'


@pytest.fixture
def web_session(monkeypatch):
    monkeypatch.setattr(NetworkHelper, 'get_local_ip_address', staticmethod(lambda: '0.0.0.0'))
    monkeypatch.setattr(NetworkHelper, 'get_remote_server_ip_address', staticmethod(lambda _url: '0.0.0.0'))
    return WebSessionFactory.create(ICookieStorage(), default_referer=f'{SITE}/', sensitive_values=[],
                                    sensitive_params=[])


def test_a_post_answered_by_302_is_followed_by_a_recorded_get_with_no_body(web_session):
    web_session.cookies.set('session', 'abc', domain='.example.com', path='/')
    with requests_mock.Mocker() as mock:
        mock.post(f'{SITE}/step-one', status_code=302, headers={'Location': f'{SITE}/step-two?from=one'})
        mock.get(f'{SITE}/step-two', text='step two')
        web_session.post(f'{SITE}/step-one', data={'username': 'someone'})

    first, second = web_session.request_session_context.entries
    assert (first.request.method, first.request.data) == ('POST', {'username': 'someone'})
    assert second.request.method == 'GET'
    assert second.request.data == {}
    assert {name.lower() for name in second.request.headers} & {'content-type', 'content-length', 'cookie'} == set()
    assert second.request.params == {'from': 'one'}
    assert [(cookie.name, cookie.value, cookie.domain) for cookie in second.request_cookies] == [
        ('session', 'abc', '.example.com')]


def test_a_post_answered_by_307_is_recorded_as_a_second_post_of_the_same_body(web_session):
    with requests_mock.Mocker() as mock:
        mock.post(f'{SITE}/old', status_code=307, headers={'Location': f'{SITE}/new'})
        mock.post(f'{SITE}/new', text='done')
        web_session.post(f'{SITE}/old', data={'quote_id': 'Q1'})

    second = web_session.request_session_context.entries[1]
    assert (second.request.method, second.request.data) == ('POST', {'quote_id': 'Q1'})
    assert second.request.headers['Content-Type'] == 'application/x-www-form-urlencoded'
