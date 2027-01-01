import json
import os
import re

import requests
from loguru import logger

from .config import COOKIE_DOMAIN, COOKIE_PATH, URL_LOGIN_STATUS, _ensure_config

_DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
)


class Auth:
    """SFACG cookie-based authentication manager.

    Login requires Tencent CAPTCHA, so password login is not supported.
    Import cookies from browser DevTools instead.

    Usage:
        auth = Auth()
        auth.load()                             # load saved cookies
        auth.import_cookies('name=val; ...')    # import from browser
        auth.validate(session)                  # check if still valid
        auth.apply(session)                     # apply to requests session
    """

    def __init__(self):
        self.is_logged_in: bool = False
        self.username: str = ''
        self._cookies: dict[str, str] = {}

    def load(self) -> bool:
        """Load saved cookies from file."""
        _ensure_config()
        if not COOKIE_PATH.exists():
            return False

        try:
            data = json.loads(COOKIE_PATH.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f'Invalid cookie file: {e}')
            return False

        self._cookies = data.get('cookies', {})
        self.username = data.get('username', '')
        self.is_logged_in = bool(self._cookies)

        if self.is_logged_in:
            logger.info(f'Loaded cookies for {self.username or "unknown user"}')
        return self.is_logged_in

    def save(self, cookies: dict[str, str], username: str = ''):
        """Save cookies to file."""
        self._cookies = cookies
        self.username = username
        self.is_logged_in = True

        _ensure_config()
        COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
        COOKIE_PATH.write_text(
            json.dumps({'cookies': cookies, 'username': username}, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        try:
            os.chmod(COOKIE_PATH, 0o600)
        except OSError:
            pass
        logger.info(f'Cookies saved to {COOKIE_PATH}')

    @classmethod
    def from_cookie_header(cls, cookie_string: str) -> 'Auth':
        if '\r' in cookie_string or '\n' in cookie_string:
            raise ValueError('请粘贴单行 Cookie 请求头。')
        cookie_string = re.sub(r'^cookie:\s*', '', cookie_string.strip(), flags=re.IGNORECASE)
        auth = cls()
        for item in cookie_string.split(';'):
            key, separator, value = item.strip().partition('=')
            if separator and re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                auth._cookies[key] = value.strip()
        if not auth._cookies:
            raise ValueError('Cookie 格式无效。')
        return auth

    def import_cookies(self, cookie_string: str) -> bool:
        """Import cookies from browser cookie string.

        Args:
            cookie_string: "name1=value1; name2=value2; ..." format
                           Copy from browser DevTools → Network → Request Headers → Cookie
        """
        try:
            cookies = self.from_cookie_header(cookie_string)._cookies
        except ValueError:
            logger.error('No valid cookies found in string')
            return False

        self.save(cookies, 'imported')
        logger.info(f'Imported {len(cookies)} cookies')
        return True

    def validate(self, session: requests.Session) -> bool:
        """Check if saved cookies are still valid."""
        self.is_logged_in = False
        if not self._cookies:
            return False

        cookie_str = '; '.join(f'{k}={v}' for k, v in self._cookies.items())
        try:
            resp = session.get(
                URL_LOGIN_STATUS,
                headers={'User-Agent': _DEFAULT_UA, 'Cookie': cookie_str},
                timeout=10,
                allow_redirects=False,
            )
        except requests.RequestException:
            logger.warning('Cookie validation network error')
            return False

        login_match = re.search(r"""\blogin['"]?\s*:\s*(?:"true"|'true'|true\b)""", resp.text, re.IGNORECASE)
        if resp.status_code == 200 and login_match:
            nickname_match = re.search(r"""\bnickname['"]?\s*:\s*(['"])(.*?)\1""", resp.text)
            self.username = nickname_match[2] if nickname_match else ''
            self.is_logged_in = True
            logger.info('Session cookies are valid')
            return True

        logger.info('Session cookies expired')
        return False

    def apply(self, session: requests.Session):
        """Apply loaded cookies to a requests session."""
        # Build cookie string and set in header to ensure correct domain matching
        cookie_str = '; '.join(f'{k}={v}' for k, v in self._cookies.items())
        session.headers['cookie'] = cookie_str
        # Also set in cookie jar for compatibility
        for name, value in self._cookies.items():
            session.cookies.set(name, value, domain=COOKIE_DOMAIN)

    def logout(self):
        """Clear saved cookies."""
        self._cookies = {}
        self.is_logged_in = False
        self.username = ''
        try:
            _ensure_config()
            if COOKIE_PATH.exists():
                COOKIE_PATH.unlink()
        except OSError as e:
            logger.warning(f'Failed to delete cookie file: {e}')
        logger.info('Logged out')
