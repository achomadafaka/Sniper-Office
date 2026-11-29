"""Publication hooks for project services included with this package."""

from pathlib import Path


def add_arguments(parser):
    parser.add_argument('--filler-ledger', type=Path, help='exact ledger configured for the installed filler')


def check(repo, sha, package, *, filler_ledger=None):
    from ..desk import invest_rollback

    package_filler = package.parent / invest_rollback.FILLER_PATH
    result = invest_rollback.check(repo, sha, filler_ledger, package_filler=package_filler, allow_other_projects=True)
    if result['state'] != 'allowed':
        raise ValueError('publish_filler_check:' + result['reason'])
