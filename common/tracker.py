"""Authenticated private-tracker session and notification page retrieval.

Reference implementation for HTML-table tracker notifications using form-based
login and a cached cookie jar. Adapt the login path or HTML selectors if your
tracker uses a different layout.
"""
from __future__ import annotations
import http.cookiejar
import os
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup


class TrackerClient:
    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.url = cfg.get('tracker', 'notifications_url')
        self.timeout = cfg.integer('services', 'timeout_seconds')
        self.cookie_path = cfg.path_for('tracker', 'session_file')
        self.s = requests.Session()
        self.s.headers['User-Agent'] = 'Mozilla/5.0 (compatible; Tracker-Notifications/1.0)'
        jar = http.cookiejar.MozillaCookieJar(str(self.cookie_path))
        if self.cookie_path.is_file():
            try:
                jar.load(ignore_discard=True, ignore_expires=False)
            except (OSError, http.cookiejar.LoadError):
                self.log.warning('Cached tracker session invalid; will log in again')
        self.s.cookies = jar

    def page(self):
        response = self.s.get(self.url, timeout=self.timeout)
        response.raise_for_status()
        if BeautifulSoup(response.text, 'html.parser').select_one('#notificationsTable') is None:
            self._login()
            response = self.s.get(self.url, timeout=self.timeout)
            response.raise_for_status()
            if BeautifulSoup(response.text, 'html.parser').select_one('#notificationsTable') is None:
                raise RuntimeError('Tracker login did not produce notifications page')
        self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
        self.s.cookies.save(ignore_discard=True, ignore_expires=True)
        os.chmod(self.cookie_path, 0o600)
        return response.text

    def _login(self):
        host = urlparse(self.url).netloc
        configured_login = (
            self.cfg.get('tracker', 'login_url')
            if self.cfg.data.has_option('tracker', 'login_url')
            else ''
        )
        login_url = configured_login or f'https://{host}/user/account/login/'
        response = self.s.get(login_url, timeout=self.timeout)
        response.raise_for_status()
        form = next((f for f in BeautifulSoup(response.text, 'html.parser').select('form')
                     if f.select_one('input[type=password]')), None)
        if form is None:
            raise RuntimeError('Tracker login form unavailable (possibly a challenge)')
        action = urljoin(response.url, form.get('action') or login_url)
        if urlparse(action).hostname != urlparse(login_url).hostname:
            raise RuntimeError('Tracker login form points to unexpected domain')
        payload, username_field, password_field = {}, None, None
        for field in form.select('input[name]'):
            ftype, name = (field.get('type') or 'text').lower(), field['name']
            if ftype in ('hidden', 'submit'):
                payload[name] = field.get('value', '')
            if ftype == 'password':
                password_field = name
            if name.casefold() in ('username', 'user', 'login', 'email') or ftype == 'email':
                username_field = name
        if not (username_field and password_field):
            raise RuntimeError('Could not identify tracker login fields')
        payload[username_field] = self.cfg.get('tracker', 'username')
        payload[password_field] = self.cfg.get('tracker', 'password')
        result = self.s.post(action, data=payload, timeout=self.timeout)
        result.raise_for_status()
        self.log.info('Tracker authenticated using configured credentials')
