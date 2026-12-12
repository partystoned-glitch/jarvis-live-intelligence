"""Prepare manifest for an operator-selected public GitHub repository. No network or publication."""
import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / 'custom_components' / 'jarvis_live' / 'manifest.json'


def prepare(repository: str) -> dict:
    if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}', repository):
        raise ValueError('Use the exact GitHub repository owner/name, not a URL.')
    owner, name = repository.split('/')
    if name in ('.', '..') or name.endswith('.git'):
        raise ValueError('Invalid repository name.')
    if owner.endswith('-') or '--' in owner:
        raise ValueError('Invalid owner.')
    url = f'https://github.com/{owner}/{name}'
    data = json.loads(MANIFEST.read_text(encoding='utf-8'))
    data.update(documentation=url, issue_tracker=url + '/issues', codeowners=['@' + owner])
    return data


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository', help='operator-approved GitHub owner/name')
    args = parser.parse_args()
    result = prepare(args.repository)
    MANIFEST.write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print('Manifest prepared locally:', result['documentation'])
    print('No network call, repository creation or publication performed.')
