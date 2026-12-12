#!/usr/bin/env python3
import argparse, json, requests
STAC_SEARCH_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
def main():
 p=argparse.ArgumentParser();p.add_argument('--bbox',nargs=4,type=float,required=True);p.add_argument('--start',required=True);p.add_argument('--end',required=True);p.add_argument('--dry-run',action='store_true');a=p.parse_args()
 payload={'bbox':a.bbox,'datetime':f'{a.start}/{a.end}','collections':['sentinel-2-l2a'],'limit':10}
 if a.dry_run: print(json.dumps(payload,indent=2)); return
 response=requests.post(STAC_SEARCH_URL,json=payload,timeout=(10,60),allow_redirects=False)
 response.raise_for_status()
 if len(response.content)>10_000_000: raise ValueError('Response exceeds 10 MB')
 print(json.dumps(response.json(),indent=2))
if __name__=='__main__': main()
