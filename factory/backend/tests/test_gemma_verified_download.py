import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('gemma_installer', Path(__file__).resolve().parents[2] / 'scripts/install_gemma_review_model.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class VerifiedGemmaDownloadTests(unittest.TestCase):
    digest = 'sha256:' + 'a' * 64
    host = 'dd20bb891979d25aebc8bec07b2b3bbc.r2.cloudflarestorage.com'

    def test_only_pinned_manifest_can_define_blobs(self):
        raw = json.dumps({'config': {'digest': self.digest, 'size': 3}, 'layers': []}).encode()
        with patch.object(installer, 'MANIFEST_SHA', hashlib.sha256(raw).hexdigest()):
            self.assertEqual(len(installer.validate_manifest(raw)), 1)
            with self.assertRaisesRegex(ValueError, 'MANIFEST_CHANGED'):
                installer.validate_manifest(raw + b' ')

    def test_redirect_must_keep_official_tls_host_port_and_exact_blob(self):
        path = '/ollama/docker/registry/v2/blobs/sha256/aa/' + 'a'*64 + '/data'
        self.assertEqual(installer.approved_destination('https://' + self.host + path + '?signature=opaque', self.digest), self.host)
        for value in ('http://' + self.host + path, 'https://evil.invalid' + path,
                      'https://' + self.host + ':444' + path, 'https://user@' + self.host + path,
                      'https://' + self.host + path + '/other', 'https://registry.ollama.ai/v2/other/blobs/' + self.digest):
            with self.subTest(value=value), self.assertRaises(ValueError):
                installer.approved_destination(value, self.digest)

    def test_fake_private_and_multicast_dns_answers_are_rejected(self):
        for address in ('198.18.0.75', '127.0.0.1', '10.0.0.1', '169.254.1.1', '224.0.0.1', '::1'):
            self.assertFalse(installer.is_public_address(address), address)
        self.assertTrue(installer.is_public_address('1.1.1.1'))

    def test_sparse_size_is_not_evidence_of_completed_download(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sparse'
            with path.open('wb') as stream:
                stream.truncate(1024)
            self.assertEqual(path.stat().st_size, 1024)
            self.assertFalse(installer.verified_blob(path, 1024, hashlib.sha256(b'x'*1024).hexdigest()))

    def curl_result(self, command, capture_output=True, *, bad_range=False):
        output = Path(command[command.index('--output')+1])
        header = Path(command[command.index('--dump-header')+1])
        output.write_bytes(b'ab')
        header.write_text('HTTP/2 206\ncontent-range: bytes ' + ('1-2/4' if bad_range else '0-1/4') + '\n')
        return SimpleNamespace(returncode=0, stdout=b'206')

    def test_range_receipt_is_verified_and_corrupted_cache_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            with patch.object(installer.subprocess, 'run', side_effect=self.curl_result) as execute:
                installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, path)
                self.assertEqual(execute.call_count, 1)
            with patch.object(installer.subprocess, 'run', side_effect=AssertionError('verified range should be reused')):
                installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, path)
            (path / '0-1.bin').write_bytes(b'zz')
            with patch.object(installer.subprocess, 'run', side_effect=self.curl_result) as execute:
                installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, path)
                self.assertEqual(execute.call_count, 1)

    def test_wrong_content_range_is_not_published_as_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            def wrong(command, capture_output=True):
                return self.curl_result(command, capture_output, bad_range=True)
            with patch.object(installer.subprocess, 'run', side_effect=wrong), self.assertRaisesRegex(ValueError, 'RANGE_RESPONSE_MISMATCH'):
                installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, Path(directory))
            self.assertFalse((Path(directory) / '0-1.bin').exists())

    def test_interrupted_receipt_is_redownloaded_under_original_range_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / '0-1.bin').write_bytes(b'ab')
            (path / '0-1.json').write_text('{')
            with patch.object(installer.subprocess, 'run', side_effect=self.curl_result) as execute:
                installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, path)
                self.assertEqual(execute.call_count, 1)
            self.assertEqual(json.loads((path / '0-1.json').read_text())['sha256'], hashlib.sha256(b'ab').hexdigest())

    def test_transient_range_timeout_retries_only_that_chunk(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def transfer(command, capture_output=True):
                calls.append(command)
                if len(calls) == 1:
                    Path(command[command.index('--output')+1]).write_bytes(b'a')
                    return SimpleNamespace(returncode=28, stdout=b'206')
                return self.curl_result(command, capture_output)
            with patch.object(installer.subprocess, 'run', side_effect=transfer), patch.object(installer.time, 'sleep'):
                installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, Path(directory))
            self.assertEqual(len(calls), 2)
            self.assertEqual((Path(directory) / '0-1.bin').read_bytes(), b'ab')

    def test_canonical_created_during_download_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            pending, canonical = Path(directory) / 'pending', Path(directory) / 'canonical'
            pending.write_bytes(b'ab')
            canonical.write_bytes(b'zz')
            with self.assertRaisesRegex(ValueError, 'CANONICAL_BLOB_CHANGED'):
                installer.publish_verified(pending, canonical, 2, hashlib.sha256(b'ab').hexdigest())
            self.assertEqual(canonical.read_bytes(), b'zz')
            self.assertEqual(pending.read_bytes(), b'ab')

    def test_certificate_failure_is_never_retried_or_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(installer.subprocess, 'run', return_value=SimpleNamespace(returncode=60, stdout=b'')) as execute:
                with self.assertRaisesRegex(ValueError, 'DOWNLOAD_FAILED_60'):
                    installer._chunk('https://official.invalid', self.host, '1.1.1.1', 4, self.digest, 0, 1, Path(directory))
                self.assertEqual(execute.call_count, 1)
            self.assertFalse((Path(directory) / '0-1.bin').exists())

    def test_atomic_publish_can_reuse_only_the_exact_verified_blob(self):
        with tempfile.TemporaryDirectory() as directory:
            pending, canonical = Path(directory) / 'pending', Path(directory) / 'canonical'
            digest = hashlib.sha256(b'ab').hexdigest()
            pending.write_bytes(b'ab')
            installer.publish_verified(pending, canonical, 2, digest)
            self.assertEqual(canonical.read_bytes(), b'ab')
            self.assertFalse(pending.exists())
            pending.write_bytes(b'ab')
            installer.publish_verified(pending, canonical, 2, digest)
            self.assertEqual(canonical.read_bytes(), b'ab')
            self.assertFalse(pending.exists())

    def test_digest_lock_excludes_an_independent_file_descriptor(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory)
            hexadecimal = 'a' * 64
            lock_path = store / ('.gemma-install-' + hexadecimal + '.lock')
            with installer.digest_lock(store, hexadecimal):
                with lock_path.open('a') as other:
                    with self.assertRaises(BlockingIOError):
                        installer.fcntl.flock(other.fileno(), installer.fcntl.LOCK_EX | installer.fcntl.LOCK_NB)
            with lock_path.open('a') as other:
                installer.fcntl.flock(other.fileno(), installer.fcntl.LOCK_EX | installer.fcntl.LOCK_NB)
                installer.fcntl.flock(other.fileno(), installer.fcntl.LOCK_UN)


if __name__ == '__main__':
    unittest.main()
