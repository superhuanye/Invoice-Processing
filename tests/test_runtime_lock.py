import os
from pathlib import Path
import subprocess
import sys

import pytest

from invoice_manager.config import AppConfig
from invoice_manager.runtime_lock import LedgerInUseError, ledger_lock


def try_lock(config):
    return subprocess.run(
        [sys.executable, '-B', '-c', '\n'.join([
            'from pathlib import Path',
            'import sys',
            'from invoice_manager.config import AppConfig',
            'from invoice_manager.runtime_lock import LedgerInUseError, ledger_lock',
            'try:',
            '    with ledger_lock(AppConfig(Path(sys.argv[1]))):',
            '        print("acquired")',
            'except LedgerInUseError:',
            '    sys.exit(11)',
        ]), str(config.root_dir)],
        env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')},
        capture_output=True, text=True, timeout=10,
    )


def test_ledger_lock_excludes_second_process_and_releases_on_exit(tmp_path):
    config = AppConfig(tmp_path / '台账 样本')
    config.data_dir.mkdir(parents=True)
    with ledger_lock(config):
        result = try_lock(config)
        assert result.returncode == 11, result.stderr
        with pytest.raises(LedgerInUseError):
            with ledger_lock(config):
                pytest.fail('second runtime acquired the same ledger')
    result = try_lock(config)
    assert result.returncode == 0 and result.stdout.strip() == 'acquired', result.stderr


def test_ledger_lock_never_opens_a_hard_link(tmp_path):
    config = AppConfig(tmp_path / 'invoices')
    config.data_dir.mkdir(parents=True)
    outside = tmp_path / 'outside.txt'
    outside.write_bytes(b'preserve original')
    os.link(outside, config.data_dir / 'app.lock')
    with pytest.raises(ValueError, match='Unsafe ledger lock'):
        with ledger_lock(config):
            pytest.fail('linked lock file was acquired')
    assert outside.read_bytes() == b'preserve original'
