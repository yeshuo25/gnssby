#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HTTPS downloader for GNSSBY.
Supports NASA Earthdata authentication and SWARM special handling.
"""

import logging
import re
import os
import time
import requests
from urllib.parse import quote

from gnssby.core.downloader import BaseDownloader
from gnssby.core.time_utils import replace_time_placeholders


class SessionWithHeaderRedirection(requests.Session):
    """
    Custom session class for NASA Earthdata authentication.

    Reference:
        https://urs.earthdata.nasa.gov/documentation/for_users/data_access/python
    """

    AUTH_HOST = 'urs.earthdata.nasa.gov'

    def __init__(self, username, password):
        super().__init__()
        self.auth = (username, password)

    def rebuild_auth(self, prepared_request, response):
        """
        Override to keep headers when redirected to/from NASA auth host.

        Args:
            prepared_request: The prepared request
            response: The response that triggered the redirect
        """
        headers = prepared_request.headers
        url = prepared_request.url

        if 'Authorization' in headers:
            original_parsed = requests.utils.urlparse(response.request.url)
            redirect_parsed = requests.utils.urlparse(url)

            if (original_parsed.hostname != redirect_parsed.hostname) and \
                    redirect_parsed.hostname != self.AUTH_HOST and \
                    original_parsed.hostname != self.AUTH_HOST:
                del headers['Authorization']


class HTTPSDownloader(BaseDownloader):
    """
    HTTPS protocol downloader.

    Supports:
        - Standard HTTPS
        - NASA Earthdata authentication (CDDIS)
        - SWARM special file listing from .txt files
    """

    # SWARM JSON list API page size (server caps individual responses)
    SWARM_LIST_PAGE_SIZE = 500

    def __init__(self, config_manager, ac_name, mode='standard'):
        """
        Initialize HTTPS downloader.

        Args:
            config_manager (ConfigManager): Configuration manager instance
            ac_name (str): Analysis center name
            mode (str): Download mode - 'standard', 'nasa', or 'swarm'
        """
        super().__init__(config_manager, ac_name)
        self.mode = mode
        self.session = None
        # Cache of SWARM directory listings keyed by normalized file path.
        # The base downloader calls list_remote_files() once per epoch even
        # when the SWARM directory does not depend on the date, so we avoid
        # hitting the server repeatedly for the same directory.
        self._swarm_list_cache = {}

        # Detect mode from config if not specified
        if mode == 'standard':
            # Check if NASA credentials are in config
            if self.config.has_option(ac_name, 'nasa_user') and \
               self.config.has_option(ac_name, 'nasa_passwd'):
                self.mode = 'nasa'
            # Check if SWARM mode is needed (can be detected from ac_name or config)
            elif 'swarm' in ac_name.lower():
                self.mode = 'swarm'

    def connect(self):
        """Establish HTTPS session."""
        if self.mode == 'nasa':
            # NASA Earthdata authentication
            username = self.config.get(self.ac_name, 'nasa_user', fallback=self.user)
            password = self.config.get(self.ac_name, 'nasa_passwd', fallback=self.passwd)

            if not username or not password:
                logging.warning("NASA credentials not found, using standard HTTPS")
                self.session = requests.Session()
            else:
                logging.debug(f"Creating NASA Earthdata session for user: {username}")
                self.session = SessionWithHeaderRedirection(username, password)

        elif self.mode == 'swarm':
            # SWARM mode uses standard session with custom headers
            self.session = requests.Session()
            self.session.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://swarm-diss.eo.esa.int/"
            })
            logging.debug("Created SWARM HTTPS session")

        else:
            # Standard HTTPS
            self.session = requests.Session()
            logging.debug("Created standard HTTPS session")

    def disconnect(self):
        """Close HTTPS session."""
        if self.session:
            self.session.close()
            logging.debug("HTTPS session closed")

    def list_remote_files(self, remote_path):
        """
        List files in remote HTTPS directory.

        Behavior depends on mode:
            - standard/nasa: Parse HTML for file links
            - swarm: Read file list from .txt file

        Args:
            remote_path (str): Remote directory URL

        Returns:
            list: List of file names
        """
        if self.mode == 'swarm':
            return self._list_swarm_files(remote_path)
        elif self.mode == 'nasa':
            return self._list_nasa_files(remote_path)
        else:
            return self._list_standard_files(remote_path)

    def _list_standard_files(self, remote_path):
        """List files via standard HTTPS by parsing HTML."""
        try:
            url = self.host + remote_path
            logging.debug(f"Fetching file list from {url}")

            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # Parse HTML for links
            html_text = response.text
            pattern = r'<a.*?href="(.*?)">'
            sub_urls = re.findall(pattern, html_text)

            # Remove duplicates
            file_list = list(set(sub_urls))

            logging.debug(f"Found {len(file_list)} files")
            return file_list

        except requests.exceptions.RequestException as e:
            logging.error(f"Failed to list files from {url}: {e}")
            raise

    def _list_nasa_files(self, remote_path):
        """List files from NASA CDDIS server."""
        try:
            url = self.host + remote_path
            logging.debug(f"Fetching NASA file list from {url}")

            # NASA CDDIS uses ?list endpoint
            response = self.session.get(url + "*?list", stream=True, timeout=30)

            if response.status_code != requests.codes.ok:
                logging.error(f"NASA server returned status code: {response.status_code}")
                raise Exception(f"HTTP {response.status_code}")

            # Parse response
            lines = response.text.split('\n')
            file_list = []

            for line in lines:
                line = line.strip()
                # Skip comments and empty lines
                if line.startswith("#") or line == "":
                    continue

                # Parse "filename size" format
                parts = line.split()
                if len(parts) >= 1:
                    filename = parts[0]
                    # Exclude metadata files
                    if filename not in ["MD5SUMS", "SHA512SUMS", "index.html"]:
                        file_list.append(filename)

            logging.debug(f"Found {len(file_list)} files from NASA")
            return file_list

        except Exception as e:
            logging.error(f"Failed to list NASA files from {url}: {e}")
            raise

    @staticmethod
    def _normalize_swarm_path(remote_path):
        """
        Convert a config-style remote path into a SWARM ``file=`` parameter.

        The config uses a leading ``#`` on the top-level ``swarm`` segment
        (e.g. ``/#swarm/Level1b/...``) so the section name and the URL root
        can be distinguished; the ``#`` is not part of the real path on the
        server.

        Example:
            ``/#swarm/Level1b/Latest_baselines/GPSx_RO/Sat_A/`` ->
            ``swarm/Level1b/Latest_baselines/GPSx_RO/Sat_A``
        """
        path = (remote_path or '').strip().strip('/')
        if path.startswith('#'):
            path = path[1:]
        return path

    def _list_swarm_files(self, remote_path):
        """
        List files from the SWARM dissemination server.

        Uses the JSON listing endpoint exposed by swarm-diss.eo.esa.int:

            https://swarm-diss.eo.esa.int/?do=list&maxfiles=N&pos=P&file=<path>

        Response shape::

            {
              "success": true,
              "results": [
                {"name": "SW_OPER_GPSA_RO_1B_...ZIP", "is_dir": false, ...},
                ...
              ]
            }

        The result is paginated via ``pos`` (1-indexed offset); we loop until
        the server returns fewer than ``maxfiles`` entries. Listings are
        cached per directory so we don't refetch the same directory for
        every epoch in the time range.
        """
        file_path = self._normalize_swarm_path(remote_path)
        if not file_path:
            logging.error(f"Empty SWARM path derived from {remote_path!r}")
            return []

        if file_path in self._swarm_list_cache:
            return self._swarm_list_cache[file_path]

        base_url = self.host.rstrip('/') + '/'
        page_size = self.SWARM_LIST_PAGE_SIZE
        pos = 1
        file_list = []

        try:
            while True:
                params = {
                    'do': 'list',
                    'maxfiles': page_size,
                    'pos': pos,
                    'file': file_path,
                }
                logging.debug(
                    f"Fetching SWARM listing: {base_url} params={params}"
                )

                response = self.session.get(base_url, params=params, timeout=60)
                if response.status_code != 200:
                    logging.error(
                        f"SWARM list request failed (HTTP {response.status_code}) "
                        f"for {file_path}"
                    )
                    break

                try:
                    data = response.json()
                except ValueError as e:
                    logging.error(f"Failed to parse SWARM JSON response: {e}")
                    break

                if not data.get('success', False):
                    logging.error(f"SWARM server reported failure: {data}")
                    break

                results = data.get('results') or []
                for item in results:
                    if item.get('is_dir'):
                        continue
                    name = item.get('name')
                    if name:
                        file_list.append(name)

                # Last page reached when the server returned fewer than the
                # requested page size.
                if len(results) < page_size:
                    break
                pos += page_size

            logging.debug(
                f"Found {len(file_list)} files from SWARM list at {file_path}"
            )
            self._swarm_list_cache[file_path] = file_list
            return file_list

        except Exception as e:
            logging.error(f"Failed to list SWARM files at {file_path}: {e}")
            return []

    def download_file(self, remote_file, local_file, remote_path=None):
        """
        Download a single file via HTTPS.

        Args:
            remote_file (str): Remote file name
            local_file (str): Local file path
            remote_path (str, optional): Remote directory URL

        Returns:
            bool: True if download successful
        """
        try:
            # Build full URL
            if self.mode == 'swarm' and remote_path:
                # SWARM: reconstruct proper URL from path
                url = self._build_swarm_url(remote_path, remote_file)
            elif remote_path:
                url = self.host.rstrip('/') + '/' + remote_path.strip('/') + '/' + remote_file
            else:
                url = self.host + '/' + remote_file

            logging.debug(f"Downloading from {url}")

            max_attempts = 3 if self.mode == 'swarm' or self.direct_download else 1
            for attempt in range(1, max_attempts + 1):
                try:
                    response = self.session.get(url, stream=True, timeout=120)
                    response.raise_for_status()

                    # Write to file
                    with open(local_file, 'wb') as f:
                        for chunk in response.iter_content(chunk_size=1024*1024):
                            if chunk:
                                f.write(chunk)

                    return True

                except requests.exceptions.RequestException as e:
                    if self.direct_download and isinstance(e, requests.exceptions.HTTPError):
                        status = e.response.status_code
                        if 400 <= status < 500 and status != 429:
                            raise
                    if attempt < max_attempts:
                        logging.warning(f"Attempt {attempt} failed, retrying... ({e})")
                        time.sleep(2 ** attempt)  # Exponential backoff
                    else:
                        raise

        except Exception as e:
            logging.error(f"Failed to download {remote_file}: {e}")
            return False

    def _build_swarm_url(self, remote_path, filename):
        """
        Build a SWARM download URL using the ``?do=download&file=`` endpoint.

        Example::

            https://swarm-diss.eo.esa.int/?do=download
                &file=swarm%2FLevel1b%2FLatest_baselines%2FGPSx_RO%2FSat_A
                      %2FSW_OPER_GPSA_RO_1B_20131127T000004_20131127T235954_0601.ZIP
        """
        dir_path = self._normalize_swarm_path(remote_path)
        full_path = f"{dir_path}/{filename}" if dir_path else filename
        base_url = self.host.rstrip('/') + '/'
        return f"{base_url}?do=download&file={quote(full_path, safe='')}"
