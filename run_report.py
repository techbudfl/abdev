#!/usr/bin/env python3
from cc_payment_report import generate_report, print_report
from config import *

# v3.0: passes monitored_payees from config
# v4.0: passes monitored_tags from config
# (either setting can be omitted from config.py; it then defaults to an empty list)
results = generate_report(
    base_url=BASE_URL,
    password=PASSWORD,
    file=FILE,
    monitored_payees=globals().get('MONITORED_PAYEES', []),
    monitored_tags=globals().get('MONITORED_TAGS', []),
    encryption_password=ENCRYPTION_PASSWORD,
    data_dir=DATA_DIR,
    cert=CERT
)

print_report(results)
