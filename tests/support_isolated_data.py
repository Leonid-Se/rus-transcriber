"""Isolate application data before test modules import the application."""
import atexit
import os
import shutil
import sys
import tempfile

if 'paths' not in sys.modules and not os.environ.get('RUS_TRANSCRIBER_DATA'):
    os.environ['RUS_TRANSCRIBER_DATA'] = tempfile.mkdtemp(prefix='rt-test-data-')
    atexit.register(shutil.rmtree, os.environ['RUS_TRANSCRIBER_DATA'], ignore_errors=True)
