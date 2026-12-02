#!/usr/bin/env python3
from __future__ import annotations

import fnmatch
import logging
import os
import queue
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pikepdf
import ocrmypdf
from pdfminer.high_level import extract_text
from watchdog.events import PatternMatchingEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver
import yaml
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler

from renaming import build_filename, resolve_duplicate

with open('./config.yml', 'r') as file:
    config = yaml.safe_load(file)

OCR_CONFIG = {**config['ocr']}
RENAME_CONFIG = config['rename']
AUTOCORRECT_CONFIG = config['autocorrect']

logger = logging.getLogger()


def delete_old_logs(log_dir, retention_days):
    now = datetime.now()
    for file in log_dir.glob('*'):
        if file.is_file():
            modified_time = datetime.fromtimestamp(file.stat().st_mtime)
            if (now - modified_time).days > retention_days:
                file.unlink()


def setup_logging(config):
    log_dir = Path(config['logging']['directory'])
    log_dir.mkdir(parents=True, exist_ok=True)  # Crée le dossier "log" s'il n'existe pas

    log_file = log_dir / config['logging']['filename']
    log_level = getattr(logging, config['logging']['level'].upper())
    log_format = config['logging']['format']

    if config['logging']['mode'] == 'daily':
        handler = TimedRotatingFileHandler(log_file, when='midnight', backupCount=config['logging']['backup_count'])
    else:
        max_bytes = config['logging']['max_size']
        handler = RotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=config['logging']['backup_count'])

    handler.setFormatter(logging.Formatter(log_format))

    logger.setLevel(log_level)
    logger.addHandler(handler)

    # Supprimez les anciens fichiers log
    delete_old_logs(log_dir, config['logging']['retention_days'])


setup_logging(config)

# pylint: disable=logging-format-interpolation


def move_to_error_folder(file_path, error_dir):
    file_path = Path(file_path)
    if not file_path.exists():
        return False
    Path(error_dir).mkdir(parents=True, exist_ok=True)
    target = Path(error_dir) / file_path.name
    if target.exists():
        target = target.with_name(f'{target.stem}_{datetime.now():%Y%m%d%H%M%S}{target.suffix}')
    shutil.move(str(file_path), str(target))
    logger.warning(f'[watcher] Moved file to error folder: {target}')
    return True


def wait_for_file_ready(file_path):
    """Wait until the file is fully written.

    A file still being copied (scanner -> NAS -> NFS) can often already be
    opened: qpdf repairs truncated PDFs. So we also require the size to stay
    the same between two checks before considering the file complete.
    """
    poll_seconds = OCR_CONFIG.get('poll_new_file_seconds', 5)
    timeout = OCR_CONFIG.get('file_ready_timeout_seconds', 300)
    deadline = time.monotonic() + timeout
    last_size = -1

    while time.monotonic() < deadline:
        try:
            size = file_path.stat().st_size
        except FileNotFoundError:
            logger.info(f'[watcher] File {file_path} disappeared, skipping')
            return False

        if size > 0 and size == last_size:
            try:
                with pikepdf.open(file_path):
                    return True
            except pikepdf.PasswordError:
                # Complete but password-protected: let OCRmyPDF report it
                # (EncryptedPdfError) so the file ends up in the error folder.
                return True
            except pikepdf.PdfError:
                pass

        logger.info(f'[watcher] File {file_path} is not ready yet')
        last_size = size
        time.sleep(poll_seconds)

    logger.error(f'[watcher] Gave up waiting for {file_path} to become ready after {timeout}s')
    return False


def build_ocr_args():
    ocr_args = {
        'language': OCR_CONFIG.get('language'),
        'image_dpi': OCR_CONFIG.get('image_dpi'),
        'use_threads': OCR_CONFIG.get('use_threads'),
        'author': OCR_CONFIG.get('author'),
        'subject': OCR_CONFIG.get('subject'),
        'rotate_pages': OCR_CONFIG.get('rotate_pages'),
        'remove_background': OCR_CONFIG.get('remove_background'),
        'deskew': OCR_CONFIG.get('deskew'),
        'oversample': OCR_CONFIG.get('oversample'),
        'optimize': OCR_CONFIG.get('optimize'),
        'tesseract_thresholding': OCR_CONFIG.get('tesseract_thresholding'),
        'tesseract_timeout': OCR_CONFIG.get('tesseract_timeout'),
        'rotate_pages_threshold': OCR_CONFIG.get('rotate_pages_threshold'),
        'pdfa_image_compression': OCR_CONFIG.get('pdfa_image_compression'),
        'progress_bar': OCR_CONFIG.get('progress_bar'),
        'jpg_quality': OCR_CONFIG.get('jpg_quality'),
        'png_quality': OCR_CONFIG.get('png_quality'),
        'jbig2_lossy': OCR_CONFIG.get('jbig2_lossy'),
        'jbig2_page_group_size': OCR_CONFIG.get('jbig2_page_group_size'),
        'tesseract_oem': OCR_CONFIG.get('tesseract_oem'),
        'force_ocr': OCR_CONFIG.get('force_ocr'),
    }
    ocr_args = {k: v for k, v in ocr_args.items() if v is not None}
    ocr_args.update(OCR_CONFIG['ocr_json_settings'])
    return ocr_args


def execute_ocrmypdf(file_path):
    file_path = Path(file_path)
    output_path = Path(OCR_CONFIG['output_directory']) / file_path.name

    logger.info("[watcher] " + "-" * 20)
    logger.info(f'[watcher] New file: {file_path}. Waiting until fully loaded...')
    if not wait_for_file_ready(file_path):
        move_to_error_folder(file_path, OCR_CONFIG['error_directory'])
        return
    logger.info(f'[watcher] Attempting to OCRmyPDF to: {output_path}')

    if OCR_CONFIG['backup_directory']:
        backup_path = Path(OCR_CONFIG['backup_directory']) / file_path.name
        logger.info(f'[watcher] Backing up file to: {backup_path}')
        shutil.copy2(file_path, backup_path)

    try:
        exit_code = ocrmypdf.ocr(
            input_file=str(file_path),
            output_file=str(output_path),
            **build_ocr_args(),
        )
    except Exception as e:  # pylint: disable=broad-except
        # Any failure (encrypted/signed/corrupt PDF, Tesseract crash, NFS error…)
        # must not stop the watcher: keep the original aside and carry on.
        logger.error(f'[watcher] OCRmyPDF failed on {file_path}: {type(e).__name__}: {e}')
        move_to_error_folder(file_path, OCR_CONFIG['error_directory'])
        return

    if exit_code != 0:
        logger.error(f'[watcher] OCRmyPDF finished with exit code {exit_code} on {file_path}')
        move_to_error_folder(file_path, OCR_CONFIG['error_directory'])
        return

    if OCR_CONFIG['on_success_delete']:
        logger.info(f'[watcher] OCR is done. Deleting: {file_path}')
        file_path.unlink()
    else:
        logger.info('[watcher] OCR is done')

    process_pdf(output_path)


def process_pdf(path):
    path_str = str(path)
    if not path_str.lower().endswith('.pdf'):
        return

    logger.info(f'[renamer] Processing file: {path_str}')
    try:
        text = extract_text(path_str)
        final_name = build_filename(text, RENAME_CONFIG, AUTOCORRECT_CONFIG)
        if final_name is None:
            logger.info(f'[renamer] No identifier found, keeping name: {os.path.basename(path_str)}')
            return

        output_dir = os.path.dirname(path_str)
        # os.rename overwrites an existing destination on POSIX, which is how the
        # 'overwrite' duplicate_strategy takes effect.
        final_name = resolve_duplicate(output_dir, final_name, RENAME_CONFIG.get('duplicate_strategy'))
        os.rename(path_str, os.path.join(output_dir, final_name))
        logger.info(f'[renamer] Processed file: {final_name}')
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'[renamer] Error processing file: {path_str}. Error: {type(e).__name__}: {e}')
        move_to_error_folder(path_str, OCR_CONFIG['error_directory'])


class FileQueue:
    """Single worker processing files one at a time, without duplicates.

    Both the watchdog events and the startup scan feed this queue, so a file
    seen twice (event + scan) is only processed once.
    """

    def __init__(self):
        self._queue = queue.Queue()
        self._pending = set()
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name='ocr-worker', daemon=True)

    def put(self, path):
        path = str(path)
        with self._lock:
            if path in self._pending:
                return
            self._pending.add(path)
        self._queue.put(path)

    def _run(self):
        while True:
            path = self._queue.get()
            try:
                if os.path.exists(path):
                    execute_ocrmypdf(path)
            except Exception:  # pylint: disable=broad-except
                logger.exception(f'[watcher] Unexpected error while processing {path}')
                try:
                    move_to_error_folder(path, OCR_CONFIG['error_directory'])
                except Exception:  # pylint: disable=broad-except
                    logger.exception(f'[watcher] Could not move {path} to the error folder')
            finally:
                with self._lock:
                    self._pending.discard(path)


class HandleObserverEvent(PatternMatchingEventHandler):
    def __init__(self, file_queue, **kwargs):
        super().__init__(**kwargs)
        self.file_queue = file_queue

    def on_created(self, event):
        self.file_queue.put(event.src_path)

    def on_moved(self, event):
        # A file renamed into place (e.g. "scan.tmp" -> "scan.pdf").
        if matches_patterns(event.dest_path):
            self.file_queue.put(event.dest_path)


def matches_patterns(path):
    name = os.path.basename(path)
    return any(fnmatch.fnmatchcase(name, p) for p in OCR_CONFIG['patterns'])


def enqueue_existing_files(file_queue):
    """Pick up files dropped while the watcher was stopped (reboot, NFS outage…)."""
    input_dir = Path(OCR_CONFIG['input_directory'])
    existing = sorted(p for p in input_dir.iterdir() if p.is_file() and matches_patterns(p))
    if not existing:
        return
    if not OCR_CONFIG['on_success_delete']:
        logger.warning(f'[watcher] {len(existing)} file(s) already in input; not processed at startup '
                       f'because on_success_delete is false (they would be processed again on every start)')
        return
    logger.info(f'[watcher] {len(existing)} file(s) already in input, adding them to the queue')
    for path in existing:
        file_queue.put(path)


def ensure_directory_exists(directory):
    if directory and not os.path.exists(directory):
        os.makedirs(directory)
        logger.info(f'[watcher] Created directory: {directory}')


def main():
    ocrmypdf.configure_logging(
        verbosity=(
            ocrmypdf.Verbosity.default
            if OCR_CONFIG['loglevel'] != 'DEBUG'
            else ocrmypdf.Verbosity.debug
        ),
        manage_root_logger=True,
    )
    logger.setLevel(OCR_CONFIG['loglevel'])
    logger.info(
        f"[watcher] Starting OCRmyPDF watcher with config:\n"
        f"Input Directory: {OCR_CONFIG['input_directory']}\n"
        f"Output Directory: {OCR_CONFIG['output_directory']}\n"
        f"Error Directory: {OCR_CONFIG['error_directory']}\n"
    )
    logger.debug(
        f"[watcher] OCR_CONFIG: {OCR_CONFIG}\n"
        f"AUTOCORRECT_CONFIG: {AUTOCORRECT_CONFIG}\n"
    )
    if 'input_file' in OCR_CONFIG['ocr_json_settings'] or 'output_file' in OCR_CONFIG['ocr_json_settings']:
        logger.error('[watcher] OCR_JSON_SETTINGS should not specify input file or output file')
        sys.exit(1)

    ensure_directory_exists(OCR_CONFIG['input_directory'])
    ensure_directory_exists(OCR_CONFIG['output_directory'])
    ensure_directory_exists(OCR_CONFIG['backup_directory'])
    ensure_directory_exists(OCR_CONFIG['error_directory'])

    file_queue = FileQueue()
    file_queue.thread.start()

    handler = HandleObserverEvent(file_queue, patterns=OCR_CONFIG['patterns'], ignore_directories=True)
    observer = PollingObserver() if OCR_CONFIG['use_polling'] else Observer()
    observer.schedule(handler, OCR_CONFIG['input_directory'], recursive=False)
    observer.start()
    logger.info('[watcher] Watching for new files...')

    enqueue_existing_files(file_queue)

    try:
        # If the watcher or the worker thread ever dies, exit with an error so
        # Docker (restart: always) restarts the container instead of leaving a
        # running container that no longer processes anything.
        while observer.is_alive() and file_queue.thread.is_alive():
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
        observer.join()
        return

    logger.critical('[watcher] Watcher or worker thread stopped unexpectedly, exiting')
    sys.exit(1)


if __name__ == "__main__":
    main()
