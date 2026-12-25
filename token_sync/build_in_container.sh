#!/bin/sh
# Run inside cdrx/pyinstaller-windows:python3 (Wine + Windows Python 3.7 + PyInstaller 3.6).
set -e
cd /src
# cryptography is only imported lazily by aupu_capture.LeafCerts; install it for
# the bundled MITM certificate signing. Without it the exe would still start
# but one-click capture would fail.
python -m pip install --upgrade "pip==24.0"
pip install cryptography==3.4.8
pyinstaller --noconfirm --clean --onefile --windowed --name AupuTokenSync \
  --icon assets/applet.ico \
  --add-data 'assets/applet.ico;assets' \
  --add-data 'assets/applet_64.png;assets' \
  --add-data 'assets/applet_256.png;assets' \
  --hidden-import aupu_capture \
  --hidden-import cryptography \
  --hidden-import cryptography.x509 \
  --hidden-import cryptography.hazmat.primitives.serialization \
  --hidden-import cryptography.hazmat.primitives.asymmetric.ec \
  aupu_token_sync.py
