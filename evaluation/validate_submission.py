#!/usr/bin/env python3
import argparse,json
p=argparse.ArgumentParser();p.add_argument('--submission',required=True);a=p.parse_args()
for n,line in enumerate(open(a.submission,encoding='utf-8'),1):
 row=json.loads(line)
 if not row.get('question_id') or not row.get('answer'): raise SystemExit(f'Invalid record at line {n}')
print('VALID')
