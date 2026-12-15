#!/usr/bin/env python3
"""Keep a date-stamped publication metadata snapshot from Europe PMC.

No model inference: this script never changes a protein's evidence classification.
Exact gene-symbol text matches are potential leads, not verified gene-specific papers.
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import tempfile
import time
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = pathlib.Path(__file__).resolve().parents[1]
ENDPOINT = 'https://www.ebi.ac.uk/europepmc/webservices/rest/search'
MAX_ATTEMPTS = 3  # Includes the initial request.
MAX_WAIT = 30
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
PARTIAL_EXIT = 3  # Distinct from runtime errors (1) and argument errors (2).


def paper_key(record):
    value = record.get('id') or record.get('pmid') or record.get('doi')
    if not value:
        raise ValueError('Europe PMC returned a paper without an identifier')
    return (record.get('source') or 'MED') + ':' + str(value)


def parse_item(record, gene, old, now):
    ident = paper_key(record)
    pmid = record.get('pmid') or old.get('pmid', '')
    doi = record.get('doi') or old.get('doi', '')
    if pmid:
        link = f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/'
    elif doi:
        link = f'https://doi.org/{doi}'
    else:
        link = old.get('url') or 'https://europepmc.org/article/' + ident.replace(':', '/', 1)
    return {
        **old, 'key': ident, 'gene': gene,
        'title': record.get('title') or old.get('title', 'Untitled'),
        'year': record.get('pubYear') or old.get('year'),
        'date': record.get('firstPublicationDate') or old.get('date', ''),
        'journal': record.get('journalTitle') or old.get('journal', ''),
        'source': record.get('source') or old.get('source', ''),
        'pmid': pmid, 'doi': doi, 'url': link,
        'first_seen': old.get('first_seen', now),
    }


def fetch_gene(gene, count=8):
    # Symbol only: aliases can be entered in a reviewed query in targets.json.
    query = f'TITLE_ABS:"{gene}" sort_date:y'
    params = urlencode({'query': query, 'resultType': 'lite', 'pageSize': count, 'format': 'json'})
    headers = {'User-Agent': 'TransporterAtlas/2.0 (public academic research)'}
    request = Request(ENDPOINT + '?' + params, headers=headers)
    with urlopen(request, timeout=22) as response:
        data = json.load(response)
    # An error payload or truncated result list must not clear the saved papers.
    total = data['hitCount']
    results = data.get('resultList', {}).get('result', [])
    if (type(total) is not int or total < 0 or not isinstance(results, list)
            or len(results) != min(total, count)):
        raise ValueError('Inconsistent Europe PMC search response')
    return results, total


def retry_delay(error, attempt):
    """Return seconds to wait, or None for a permanent error or long cooldown."""
    delay = 2 ** attempt
    # HTTPError subclasses URLError. Check the status before unwrapping reason.
    if isinstance(error, HTTPError):
        hint = (error.headers or {}).get('Retry-After')
        if error.code not in RETRYABLE_HTTP:
            return None
        if hint:
            try:
                if hint.strip().isdigit():
                    wait = int(hint)
                else:
                    until = parsedate_to_datetime(hint)
                    wait = (until - dt.datetime.now(dt.timezone.utc)).total_seconds()
                delay = max(delay, wait)
            except (TypeError, ValueError, OverflowError):
                pass  # Invalid Retry-After. Use the normal backoff.
    else:
        reason = error.reason if isinstance(error, URLError) else error
        if not isinstance(reason, (TimeoutError, ConnectionError, IncompleteRead)):
            return None
    return delay if delay <= MAX_WAIT else None


def fetch_with_retries(fetch, gene):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fetch(gene)
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if isinstance(error, HTTPError):
                error.close()  # Release the response body before waiting.
            delay = retry_delay(error, attempt)
            if attempt == MAX_ATTEMPTS or delay is None:
                raise
            reason = str(error) or type(error).__name__
            print(f'{gene} attempt {attempt}/{MAX_ATTEMPTS} failed ({reason}). Retrying in {delay:g}s.')
            time.sleep(delay)


def report(checked, total, errors, summary_file):
    state = 'FAILED' if not checked else 'PARTIAL' if errors else 'COMPLETE'
    message = f'Literature refresh {state} — {checked}/{total} targets checked'
    if errors:
        genes = ', '.join(e['gene'] for e in errors)
        message += f'\n\nFailed lookups ({len(errors)}) — {genes}'
    print(message)
    for error in errors:
        print(f"  {error['gene']}: {error['error']}")
    if summary_file:
        with open(summary_file, 'a', encoding='utf-8') as summary:
            print('### ' + message, file=summary)


def update(fetch=fetch_gene, now=None, sleep=0.1, *, summary_file=None):
    now = now or dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    targets = json.loads((ROOT / 'data/targets.json').read_text(encoding='utf-8'))['targets']
    path = ROOT / 'data/literature.json'
    old = json.loads(path.read_text(encoding='utf-8'))
    old_papers = old.get('papers', [])
    old_by = {(p['gene'], p['key']): p for p in old_papers}
    per = old.get('per_target', {})
    papers, errors = [], []

    for target in targets:
        gene = target['gene']
        try:
            results, total = fetch_with_retries(fetch, gene)
            current = []
            for record in results:
                prior = old_by.get((gene, paper_key(record)), {})
                current.append(parse_item(record, gene, prior, now[:10]))
        except Exception as error:
            # Keep the prior batch and last_checked even if only one record was invalid.
            reason = str(error) or type(error).__name__
            errors.append({'gene': gene, 'error': reason[:200]})
            papers.extend(p for p in old_papers if p['gene'] == gene)
        else:
            papers.extend(current)
            per[gene] = {
                **per.get(gene, {}), 'last_checked': now[:10],
                'hit_count': total, 'items_indexed': len(current),
            }
        if sleep:
            time.sleep(sleep)

    checked = len(targets) - len(errors)
    if not checked:
        report(checked, len(targets), errors, summary_file)
        raise RuntimeError('All literature lookups failed. Preserving existing snapshot.')

    papers.sort(key=lambda p: (p['gene'], p.get('date') or '', p.get('title') or ''), reverse=True)
    out = {
        **old, 'last_full_run': old.get('last_full_run') if errors else now,
        'last_attempted_run': now, 'per_target': per, 'sync_failures': errors,
        'papers': papers,
    }
    # A failed write must never truncate the last usable snapshot.
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = pathlib.Path(tmp) / path.name
        staged.write_text(json.dumps(out, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        staged.replace(path)
    report(checked, len(targets), errors, summary_file)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--no-sleep', action='store_true', help='Skip pauses between targets')
    args = parser.parse_args(argv)
    result = update(sleep=0 if args.no_sleep else 0.1, summary_file=os.getenv('GITHUB_STEP_SUMMARY'))
    return PARTIAL_EXIT if result['sync_failures'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
