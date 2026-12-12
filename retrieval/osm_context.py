#!/usr/bin/env python3
import argparse, json, requests
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
def main():
 p=argparse.ArgumentParser();p.add_argument('--lat',type=float,required=True);p.add_argument('--lon',type=float,required=True);p.add_argument('--radius',type=int,default=2000);p.add_argument('--dry-run',action='store_true');a=p.parse_args()
 if not -90<=a.lat<=90 or not -180<=a.lon<=180 or not 50<=a.radius<=5000: raise SystemExit('Invalid bounds')
 query=f'[out:json][timeout:60];(way(around:{a.radius},{a.lat},{a.lon})[waterway~"river|stream|dam|weir"];node(around:{a.radius},{a.lat},{a.lon})[waterway~"dam|weir"];);out geom;'
 if a.dry_run: print(query);return
 response=requests.post(OVERPASS_URL,data={'data':query},timeout=(10,90),allow_redirects=False)
 response.raise_for_status()
 if len(response.content)>10_000_000: raise ValueError('Response exceeds 10 MB')
 print(json.dumps(response.json(),indent=2))
if __name__=='__main__': main()
