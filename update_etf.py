# -*- coding: utf-8 -*-
"""Update the two ETF records from TWSE's published distribution disclosures."""
from __future__ import print_function, unicode_literals

import argparse
import datetime
import io
import json
import os
import re
import sys
import tempfile
import time
import unicodedata

try:  # Python 3
    from html.parser import HTMLParser
    from urllib.request import Request, urlopen
except ImportError:  # Python 2.7
    from HTMLParser import HTMLParser
    from urllib2 import Request, urlopen


MOPS = 'https://mops.twse.com.tw/mops/web/t108sb30'
TWSE = 'https://www.twse.com.tw/zh/ETFortune/dividendList'
TICKERS = ('00878', '00919')
DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data.json')


class DividendTable(HTMLParser):
    """Collect text cells only from the TWSE dividend table."""

    def __init__(self):
        HTMLParser.__init__(self)
        self.in_table = False
        self.row = None
        self.parts = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        if tag == 'table' and dict(attrs).get('id') == 'myTable':
            self.in_table = True
        if self.in_table and tag == 'tr':
            self.row = []
        if self.row is not None and tag == 'td':
            self.parts = []

    def handle_data(self, text):
        if self.parts is not None:
            self.parts.append(text)

    def handle_endtag(self, tag):
        if tag == 'td' and self.parts is not None:
            self.row.append(unicodedata.normalize('NFKC', ' '.join(self.parts)).strip())
            self.parts = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == 'table':
            self.in_table = False


def parse_latest(html, ticker):
    table = DividendTable()
    table.feed(html)
    table.close()
    records = []
    for cells in table.rows:
        if len(cells) < 7 or cells[0] != ticker:
            continue
        date_match = re.match(r'^(\d{3,4})年(\d{1,2})月(\d{1,2})日$', cells[2])
        if not date_match:
            continue
        year, month, day = map(int, date_match.groups())
        if year < 1911:
            year += 1911
        ex_date = datetime.date(year, month, day).isoformat()
        payout = cells[5].replace(',', '').strip()
        amount = float(payout) if re.match(r'^\d+(?:\.\d+)?$', payout) else None
        ratio_match = re.search(r'(?:股利所得|54C)\s*占比\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%', cells[6])
        ratio = float(ratio_match.group(1)) if ratio_match else None
        if ratio is not None and not 0 <= ratio <= 100:
            raise ValueError('Invalid dividend income percentage for ' + ticker)
        records.append((ex_date, amount, ratio))
    if not records:
        raise ValueError('No distribution rows found for ' + ticker)
    return max(records, key=lambda record: (record[0], record[1] is not None, record[2] is not None))


def fetch_list(ticker, year):
    # The legacy MOPS query can deny automated access. TWSE publishes the same
    # distribution data and disclosed composition in its ETF e添富 listing.
    url = '{}?endDate={}&startDate={}&stkNo={}'.format(TWSE, year, year - 1, ticker)
    request = Request(url, headers={'User-Agent': 'TW-ETF-Dividend-Calculator/1.0'})
    response = urlopen(request, timeout=25)
    try:
        html = response.read().decode('utf-8')
    finally:
        response.close()
    return parse_latest(html, ticker), url


def merge_disclosure(previous, disclosure, url):
    ex_date, amount, ratio = disclosure
    if ex_date < previous['exDate']:
        return previous
    same_date = ex_date == previous['exDate']
    if same_date and amount is None and ratio is None:
        return previous

    result = dict(previous) if same_date else {'compositionDate': None}
    result.update(exDate=ex_date, source='twse', sourceUrl=url, announcementIndex=MOPS)
    result['dividend'] = amount if amount is not None else result.get('dividend')
    if ratio is not None:
        result['taxableRatio'] = ratio
    elif not same_date or previous.get('source') == 'initial':
        result['taxableRatio'] = None
    announced = amount is not None and result.get('taxableRatio') is not None
    result['status'] = 'announced' if announced else 'pending'
    return result


def replace_file(source, destination):
    if os.name != 'nt' or hasattr(os, 'replace'):
        getattr(os, 'replace', os.rename)(source, destination)
        return

    # Python 2 on Windows cannot replace an existing target with os.rename.
    import ctypes
    if not ctypes.windll.kernel32.MoveFileExW(source, destination, 1):
        raise ctypes.WinError()


def save_json(path, data):
    path = os.path.abspath(path)
    handle, temp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix='.tmp')
    try:
        with io.open(handle, 'w', encoding='utf-8', newline='\n') as target:
            text = json.dumps(data, ensure_ascii=True, sort_keys=True, indent=2,
                              separators=(',', ': '))
            if not isinstance(text, type('')):
                text = text.decode('ascii')
            target.write(text + '\n')
        if sys.version_info[0] == 2 and not isinstance(temp_path, type('')):
            temp_path = temp_path.decode(sys.getfilesystemencoding())
        replace_file(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', default=DEFAULT_PATH, help='Path to data.json')
    parser.add_argument('--dry-run', action='store_true', help='Check sources without writing')
    args = parser.parse_args()

    path = args.data
    if not isinstance(path, type('')):
        path = path.decode(sys.getfilesystemencoding())
    with io.open(path, encoding='utf-8') as source:
        original = json.load(source)
    data = dict(original)
    year = time.gmtime(time.time() + 8 * 3600).tm_year

    for ticker in TICKERS:
        try:
            disclosure, url = fetch_list(ticker, year)
            record = merge_disclosure(data[ticker], disclosure, url)
        except (IOError, ValueError) as error:
            sys.stderr.write('{}: {}\n'.format(ticker, error))
            return 1
        data[ticker] = record
        ratio = record['taxableRatio']
        ratio_label = 'pending' if ratio is None else '{}%'.format(ratio)
        print('{} {}: {} / {} ({})'.format(ticker, record['exDate'],
              record['dividend'], ratio_label, record['status']))

    if not args.dry_run and data != original:
        save_json(path, data)
    return 0


if __name__ == '__main__':
    sys.exit(main())
