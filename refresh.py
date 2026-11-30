"""Weekly NHL Goalie Lifeline Index, preserving the published Pythagorean model."""
import argparse, csv, datetime as dt, io, json, math, os, re, urllib.request, urllib.error, zipfile
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup

ROOT=Path(__file__).resolve().parent
SEASON=2026
API='https://api-web.nhle.com/v1'
BASE_DATE='2026-11-09'

# Previously documented MoneyPuck goal omissions (November 25 validation).
# Each exception requires an exact game, scoring team, observed and official
# non-shootout goal count. The opponent must still reconcile exactly.
KNOWN_GOAL_OMISSIONS={
    2026020065: ('VGK', 2, 3),
    2026020131: ('NSH', 4, 5),
}

def reconcile_goals(gid,h,a,observed_h,observed_a,official_h,official_a):
    if (observed_h,observed_a)==(official_h,official_a):
        return
    known=KNOWN_GOAL_OMISSIONS.get(gid)
    if known:
        team,observed,official=known
        home_match=(team==h and (observed_h,official_h)==(observed,official) and observed_a==official_a)
        away_match=(team==a and (observed_a,official_a)==(observed,official) and observed_h==official_h)
        if home_match or away_match:
            print(f'WARNING: Previously documented shot-data omission: game {gid}, {team}, {observed} vs {official} goals. Retaining available shot inputs and official standings totals; no imputation.',flush=True)
            return
    raise ValueError(f'Goal reconciliation failed for {gid}: {observed_h}-{observed_a} vs {official_h}-{official_a}')

class DataNotReady(ValueError):
    """A game day is not yet complete in the source feeds."""

def require_ready(condition,message):
    if not condition: raise DataNotReady(message)

def require(condition,message):
    if not condition: raise ValueError(message)

def download(url):
    with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'CSB Goalie Lifeline Index research refresh/1.0'}),timeout=90) as r:
        return r.read()

def code(x):
    return {'LA':'LAK','NJ':'NJD','SJ':'SJS','TB':'TBL','MON':'MTL','VEG':'VGK','UTA':'UTA'}.get(str(x).strip().upper(),str(x).strip().upper())

def localized(v): return v['default'] if isinstance(v,dict) else v

def games_from_schedule(cutoff):
    date=dt.date(SEASON,10,1); end=dt.date.fromisoformat(cutoff); games={}
    while date<=end:
        data=json.loads(download(f'{API}/schedule/{date.isoformat()}'))
        require('gameWeek' in data,'Missing NHL gameWeek')
        for day in data['gameWeek']:
            if day['date']>cutoff: continue
            for g in day['games']:
                if g['gameType']!=2: continue
                if g['gameState'] not in ('OFF','FINAL'):
                    require_ready(g.get('gameScheduleState') in ('PPD','CNCL'),'Unfinished regular-season game at cutoff: '+str(g['id']))
                    continue
                games[int(g['id'])]=dict(g,gameDate=day['date'])
        date+=dt.timedelta(days=7)
    require(games,'No completed games'); return list(games.values())

def schedule_totals(games):
    totals=defaultdict(lambda:dict(gp=0,points=0,gf=0,ga=0))
    expected={}
    for g in games:
        gid=int(g['id']); require(gid not in expected,'Duplicate official game')
        h,a=g['homeTeam'],g['awayTeam']; hc,ac=code(h['abbrev']),code(a['abbrev']); hs,away=int(h['score']),int(a['score'])
        period=g.get('gameOutcome',{}).get('lastPeriodType') or g.get('periodDescriptor',{}).get('periodType')
        require(period in ('REG','OT','SO') and hs!=away,'Missing final result type '+str(gid))
        for c,for_,against in [(hc,hs,away),(ac,away,hs)]:
            t=totals[c]; t['gp']+=1;t['points']+=2 if for_>against else int(period in ('OT','SO'));t['gf']+=for_;t['ga']+=against
        # NHL final scores include one deciding shootout goal; shot data must exclude shootout attempts.
        expected[gid]=(hc,ac,hs-int(period=='SO' and hs>away),away-int(period=='SO' and away>hs))
    return totals,expected

def shot_totals(raw,expected):
    if raw[:2]==b'PK':
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            files=[n for n in z.namelist() if n.lower().endswith('.csv') and not n.startswith('__MACOSX')];require(len(files)==1,'Expected one CSV inside ZIP');raw=z.read(files[0])
    rows=csv.DictReader(io.StringIO(raw.decode('utf-8-sig')))
    required={'game_id','homeTeamCode','awayTeamCode','isHomeTeam','shotOnEmptyNet','xGoal','goal','period'}
    require(required.issubset(rows.fieldnames or []),'Missing shot columns: '+str(required-set(rows.fieldnames or [])))
    teams=defaultdict(lambda:dict(xga=0.0,goalie_ga=0)); goals=defaultdict(int); counts=defaultdict(int); seen=set()
    for r in rows:
        gid=int(float(r['game_id']));gid=gid if gid>=1_000_000_000 else SEASON*1_000_000+gid
        if gid not in expected: continue
        if int(float(r['period']))>4: continue # regular season shootout
        h,a=code(r['homeTeamCode']),code(r['awayTeamCode']);require((h,a)==expected[gid][:2],f'Team mismatch {gid}')
        home=int(float(r['isHomeTeam'])); empty=int(float(r['shotOnEmptyNet']));goal=int(float(r['goal']));xg=float(r['xGoal']);require(home in (0,1) and empty in (0,1) and goal in (0,1) and math.isfinite(xg) and 0<=xg<=1,'Invalid shot values')
        # Original source records contain unblocked attempts, including misses.
        shoot=h if home else a; defend=a if home else h
        if r.get('shotID'):
            key=(gid,r['shotID']); require(key not in seen,f'Duplicate shot {key}');seen.add(key)
        counts[gid,shoot]+=1;goals[gid,shoot]+=goal
        if not empty: teams[defend]['xga']+=xg;teams[defend]['goalie_ga']+=goal
    for gid,(h,a,hg,ag) in expected.items():
        require_ready(counts[gid,h]>0 and counts[gid,a]>0,f'Missing shot data for {gid}')
        reconcile_goals(gid,h,a,goals[gid,h],goals[gid,a],hg,ag)
    require(len(teams)==32,'Incomplete goalie dataset');return teams

def calculate(totals,shots,names):
    require(set(totals)==set(shots)==set(names),'Team sets disagree')
    factor=sum(x['goalie_ga'] for x in shots.values())/sum(x['xga'] for x in shots.values());result=[]
    for c,t in totals.items():
        s=shots[c];gsaa=s['xga']*factor-s['goalie_ga'];gf=t['gf'];ga=t['ga'];gp=t['gp'];p=t['points']
        require(gp>0 and gf>0 and ga+gsaa>=0,'Invalid model input for '+c)
        share=lambda against:gf**2/(gf**2+against**2)
        impact=2*gp*(share(ga)-share(ga+gsaa))
        result.append(dict(team=names[c],code=c,games=gp,actual=p,average=round(p-impact,3),impact=round(impact,3),xga=s['xga'],goalie_ga=s['goalie_ga'],gf=gf,ga=ga,gsaa=gsaa,league_factor=factor,_raw=impact))
    result.sort(key=lambda x:(-x['_raw'],x['team']))
    for i,r in enumerate(result,1):r['rank']=i;del r['_raw']
    require(abs(sum(r['gsaa'] for r in result))<1e-7,'League GSAA does not reconcile')
    return result

def standings_values(standings):
    require(len(standings)==32,'Expected 32 NHL standings rows')
    values={}; names={}
    for row in standings:
        c=code(localized(row['teamAbbrev']))
        require(c not in values,'Duplicate standings team: '+c)
        names[c]=localized(row['teamName']); vals={}
        for key,src in [('gp','gamesPlayed'),('points','points'),('gf','goalFor'),('ga','goalAgainst')]:
            alt={'goalFor':'goalsFor','goalAgainst':'goalsAgainst'}.get(src,src)
            value=row.get(src,row.get(alt)); require(value is not None,f'Missing standings field: {c} {src}')
            vals[key]=int(value)
        values[c]=vals
    return values,names

def standings_mismatches(totals,standings):
    official,_=standings_values(standings)
    problems=[]
    for c in sorted(set(official)|set(totals)):
        for key in ('gp','points','gf','ga'):
            a=official.get(c,{}).get(key); b=totals.get(c,{}).get(key)
            if a!=b: problems.append(f'{c} {key}: standings={a}, schedule={b}')
    return problems

def validate_standings(totals,standings):
    problems=standings_mismatches(totals,standings)
    require(not problems,'NHL standings/schedule mismatch: '+'; '.join(problems))
    return standings_values(standings)[1]

@lru_cache(maxsize=32)
def club_season_games(team):
    season=f'{SEASON}{SEASON+1}'
    payload=json.loads(download(f'{API}/club-schedule-season/{team}/{season}'))
    require(isinstance(payload.get('games'),list),f'Missing club schedule for {team}')
    return payload['games']

def game_signature(g):
    h,a=g['homeTeam'],g['awayTeam']
    period=g.get('gameOutcome',{}).get('lastPeriodType') or g.get('periodDescriptor',{}).get('periodType')
    return (code(h['abbrev']),code(a['abbrev']),int(h['score']),int(a['score']),period)

def recover_schedule(games,cutoff,standings):
    official,_=standings_values(standings)
    merged={int(g['id']):g for g in games}; club_seen=set(); added=[]
    for c in sorted(official):
        for g in club_season_games(c):
            if g['gameType']!=2: continue
            day=g.get('gameDate'); require(isinstance(day,str),f'Missing club schedule date for {g["id"]}')
            if day>cutoff: continue
            if g['gameState'] not in ('OFF','FINAL'):
                require_ready(g.get('gameScheduleState') in ('PPD','CNCL'),f'Unfinished club schedule game at cutoff: {g["id"]}')
                continue
            gid=int(g['id']); sig=game_signature(g)
            require(c in sig[:2],f'Unexpected team in club schedule {c}: {gid}')
            club_seen.add(gid)
            if gid in merged:
                require(game_signature(merged[gid])==sig,f'Official schedule sources disagree for game {gid}')
            else:
                merged[gid]=g;added.append(gid)
    require(club_seen,'No completed club schedule games')
    print(f'Schedule recovery through {cutoff}: added {len(added)} official games: {sorted(added)}',flush=True)
    return list(merged.values())

def reconciled_schedule(cutoff,standings,require_game_day=False):
    games=games_from_schedule(cutoff)
    totals,expected=schedule_totals(games)
    problems=standings_mismatches(totals,standings)
    if problems:
        print('League schedule mismatch; checking official club season schedules: '+'; '.join(problems),flush=True)
        games=recover_schedule(games,cutoff,standings)
        totals,expected=schedule_totals(games)
    # A fully completed schedule can precede the official standings refresh.
    official,_=standings_values(standings)
    if set(official)==set(totals) and any(official[c]['gp']<totals[c]['gp'] for c in official) and all(official[c][k]<=totals[c][k] for c in official for k in ('gp','points','gf','ga')) and all(official[c]['gp']!=totals[c]['gp'] or official[c]==totals[c] for c in official):
        raise DataNotReady('Official standings have not caught up with completed schedule games')
    names=validate_standings(totals,standings)
    if require_game_day and not any(g.get('gameDate')==cutoff for g in games):
        raise DataNotReady('No completed regular-season games on '+cutoff)
    print(f'Official schedule reconciled through {cutoff}: {len(expected)} games, all 32 teams.',flush=True)
    return totals,expected,names

def fmt(v,signed=False):return (('+' if v>0 else '−' if v<0 else '')+f'{abs(v):.3f}') if signed else f'{v:.3f}'
def cutoff_label(cutoff):
    day=dt.date.fromisoformat(cutoff)
    return f"Through {day:%b} {day.day}, {day.year}"

def render(snapshots):
    latest=max(snapshots); rows=snapshots[latest]['teams']; day=dt.date.fromisoformat(latest)
    long=f"{day:%B} {day.day}, {day.year}"; short=f"{day:%b}. {day.day}, {day.year}"
    h=(ROOT/'template.html').read_text().replace('November 25, 2026',long).replace('Nov. 25, 2026',short)
    h=h.replace('const LATEST="2026-11-25";',f'const LATEST="{latest}";')
    # Adjust only snapshot presentation, keeping the original template file intact.
    h=h.replace('Latest recalculated snapshot · See methodology for source coverage.', 'Select a rankings snapshot')
    h=h.replace('Latest validated snapshot · See methodology for source coverage.', 'Select a rankings snapshot')
    h=h.replace('Weekly refresh delayed · Showing last validated snapshot.', 'Scheduled refresh delayed · Showing last validated snapshot.')
    h=h.replace("(date===LATEST?'Latest · ':'Historical · ')", "(date===LATEST?'Latest · ':'')")
    soup=BeautifulSoup(h,'html.parser')
    soup.select_one('#csb-snapshot-data').string=json.dumps(snapshots,ensure_ascii=False).replace('<','\\u003c')
    menu=soup.select_one('#csb-snapshot-menu'); menu.summary.string='Latest · '+cutoff_label(latest)
    panel=menu.select_one('.csb-snapshot-options');panel.clear()
    note=soup.new_tag('p',id='csb-refresh-schedule')
    note['style']='margin:8px 0 0;font-size:13px;color:inherit;opacity:.9'
    note.string='Scheduled refreshes every Monday and Thursday.'
    menu.insert_after(note)
    for d in sorted(snapshots,reverse=True):
        label=cutoff_label(d); actual=dt.date.fromisoformat(d); a=soup.new_tag('a',href='#');a['data-snapshot']=d;a['data-week-label']=label
        a.string=('Latest · ' if d==latest else '')+label
        a['aria-label']=a.string+f'; games through {actual:%B} {actual.day}, {actual.year}'
        if d==latest:a['aria-current']='page'
        panel.append(a)
    stats=[32,sum(r['impact']>0 for r in rows),sum(r['impact']<0 for r in rows),rows[0]['impact']-rows[-1]['impact']]
    for i,(el,v) in enumerate(zip(soup.select('.csb-statband .csb-counter'),stats)):
        el['data-n']=str(v)
        if i==3:
            el['data-dec']='2'  # Also applies to JavaScript animation and snapshot switching.
            el.string=f'{v:.2f}'
            el.parent.select_one('span').string='Goaltending impact gap (best vs. worst)'
        else:
            el.string=str(v)
    b=rows[0]; vals={'#csb-ex-rank':f"#{b['rank']}",'#csb-ex-impact':f"{b['impact']:+.2f}",'#csb-ex-actual':str(b['actual']),'#csb-ex-average':f"{b['average']:.2f}",'#csb-ex-games':f"{b['games']} games played"}
    vals['#csb-team-name']=b['team']
    team_codes=json.loads(re.search(r'const TEAM_CODES=(\{.*?\});',h).group(1))
    vals['#csb-team-code']=team_codes.get(b['team'],b['team'][:3].upper())
    for sel,val in vals.items():soup.select_one(sel).string=val
    # The existing JS initializes charts, tables, downloads and the explorer from DATA.
    return str(soup)

def validate_snapshot(snap):
    rows=snap['teams'];require(len(rows)==32 and len({r['team'] for r in rows})==32,'Invalid team set')
    require([r['rank'] for r in rows]==list(range(1,33)),'Invalid ranks')
    require(all(math.isfinite(r['impact']) and abs(r['actual']-r['average']-r['impact'])<=.002 for r in rows),'Invalid point totals')
    require(all(a['impact']>=b['impact'] for a,b in zip(rows,rows[1:])),'Unsorted impact')

def publish(rows,cutoff,baseline=False):
    site=ROOT/'site';archive=site/'archive';archive.mkdir(parents=True,exist_ok=True)
    snaps={p.stem:json.loads(p.read_text()) for p in archive.glob('????-??-??.json')}
    require(not snaps or cutoff>=max(snaps),'Refusing to overwrite latest with older data')
    public=[{k:r[k] for k in ('rank','team','games','actual','average','impact')} for r in rows]
    output={'cutoff':cutoff,'status':'archived_baseline' if baseline else 'validated','teams':public}
    snaps[cutoff]=output
    for snap in snaps.values():validate_snapshot(snap)
    dates=sorted(snaps); previous=dates[-2] if len(dates)>1 else None
    old={r['team']:r for r in snaps[previous]['teams']} if previous else {}
    changes=[]
    for r in public:
        if r['team'] in old:
            p=old[r['team']];changes.append({'team':r['team'],'previous_rank':p['rank'],'rank':r['rank'],'rank_change':p['rank']-r['rank'],'impact_change':round(r['impact']-p['impact'],3),'impact':r['impact']})
    page=render(snaps)
    (archive/f'{cutoff}.json').write_text(json.dumps(output,indent=2,ensure_ascii=False))
    (site/'index.html').write_text(page,encoding='utf-8')
    (ROOT/'index.html').write_text(page,encoding='utf-8')
    (site/'data.json').write_text(json.dumps(output,indent=2,ensure_ascii=False))
    (site/'snapshots.json').write_text(json.dumps({'latest':cutoff,'cutoffs':dates},indent=2))
    with (site/'rankings.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    if changes:
        with (ROOT/'weekly_changes.csv').open('w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=list(changes[0]));w.writeheader();w.writerows(changes)
    report=[f'# NHL Goalie Lifeline Index — through {cutoff}',f'Comparison cutoff: {previous or "none"}. Changes are differences in cumulative modeled estimates, not actual weekly standings points.','## Highest modeled impact']
    report += [f"- {r['team']}: {r['impact']:+.3f} points" for r in public[:5]]
    report += ['## Lowest modeled impact']+[f"- {r['team']}: {r['impact']:+.3f} points" for r in reversed(public[-5:])]
    for label,subset in [('Largest increases',sorted(changes,key=lambda r:-r['impact_change'])[:5]),('Largest decreases',sorted(changes,key=lambda r:r['impact_change'])[:5])]:
        report += ['## '+label]+[f"- {r['team']}: {r['impact_change']:+.3f} points; rank {r['previous_rank']} → {r['rank']}" for r in subset]
    (ROOT/'outreach_insights.md').write_text('\n\n'.join(report)+'\n',encoding='utf-8')

def select_latest(run, today, floor, max_lookback=7):
    """Try today, then prior days for readiness errors only. Never regress the archive."""
    for offset in range(max_lookback+1):
        candidate=today-dt.timedelta(days=offset)
        if candidate<floor: break
        cutoff=candidate.isoformat()
        print('Checking available data through',cutoff,flush=True)
        try:
            rows=run(cutoff)
        except DataNotReady as exc:
            print(f'Data not ready through {cutoff}: {exc}',flush=True)
            if candidate==floor: raise
            continue
        return cutoff,rows
    raise DataNotReady('No validated cutoff within the last seven days without regressing the published snapshot')

def main():
    p=argparse.ArgumentParser();p.add_argument('--cutoff',default='auto',help='YYYY-MM-DD or auto (latest fully validated date)');p.add_argument('--shots',help='Local approved MoneyPuck CSV/ZIP');p.add_argument('--shots-url',default=os.getenv('MP_SHOTS_URL'));p.add_argument('--baseline',action='store_true');p.add_argument('--check-baseline',action='store_true');args=p.parse_args()
    old=json.loads((ROOT/'baseline.json').read_text())
    if args.baseline:publish(old,BASE_DATE,True);return
    require(args.shots or args.shots_url,'Supply an approved shot file or MP_SHOTS_URL')
    require(os.getenv('MP_PERMISSION')=='yes' or args.shots,'Confirm permission for automated MoneyPuck use first (MP_PERMISSION=yes)')
    today=dt.datetime.now(ZoneInfo('America/New_York')).date()
    archive=ROOT/'site'/'archive'
    existing=sorted(p.stem for p in archive.glob('????-??-??.json'))
    floor=dt.date.fromisoformat(existing[-1]) if existing else dt.date.fromisoformat(BASE_DATE)
    automatic=args.cutoff in ('auto','')
    if not automatic:
        requested=dt.date.fromisoformat(args.cutoff)
        require(floor<=requested<=today,'Cutoff must not predate the latest archive or exceed today Eastern time')
    raw=Path(args.shots).read_bytes() if args.shots else download(args.shots_url)
    def run(cutoff,require_game_day=False):
        try:
            standings=json.loads(download(f'{API}/standings/{cutoff}'))['standings']
        except urllib.error.HTTPError as exc:
            if require_game_day and cutoff==today.isoformat() and exc.code==404:
                raise DataNotReady('Current-day standings not yet available') from exc
            raise
        totals,expected,names=reconciled_schedule(cutoff,standings,require_game_day); shots=shot_totals(raw,expected); return calculate(totals,shots,names)
    if args.check_baseline:
        check=run(BASE_DATE); by={r['code']:r for r in check}
        for r in old:
            q=by[r['code']]; require(q['games']==r['games'] and q['actual']==r['actual'] and abs(q['impact']-r['impact'])<=.01,f'Baseline mismatch for {r["team"]}: {q["impact"]} vs {r["impact"]}; review data/model before publishing')
        print('Historical baseline reproduced within 0.01 points for every team.')
    if args.check_baseline:
        reference=json.loads((ROOT/'reference_nov25.json').read_text())['teams']
        historical=run('2026-11-25')
        by_name={r['team']:r for r in historical}
        for r in reference:
            q=by_name.get(r['team']); require(q is not None and q['games']==r['games'] and q['actual']==r['actual'] and abs(q['impact']-r['impact'])<=.01, 'Nov 25 baseline mismatch: '+r['team'])
        print('November 25 reference reproduced within 0.01 points for every team.')
    if automatic:
        cutoff,rows=select_latest(lambda day: run(day,require_game_day=(day!=floor.isoformat())),today,floor)
    else:
        cutoff=args.cutoff; rows=historical if args.check_baseline and cutoff=='2026-11-25' else run(cutoff)
    if automatic and existing and cutoff==existing[-1]:
        print('No newer complete date available; retaining existing cutoff '+cutoff,flush=True)
        # Regenerate the presentation from the existing archive, even when the
        # cutoff is unchanged (e.g. after a dropdown design or schedule update).
        # Do not overwrite historical data or comparison outputs.
        snapshots={d:json.loads((archive/f'{d}.json').read_text()) for d in existing}
        for snap in snapshots.values():validate_snapshot(snap)
        page=render(snapshots)
        (ROOT/'site'/'index.html').write_text(page,encoding='utf-8')
        (ROOT/'index.html').write_text(page,encoding='utf-8')
        if os.getenv('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as f: f.write(f'No newer complete date available. Retaining {cutoff}.\n\n')
        return
    publish(rows,cutoff);print('Validated cutoff',cutoff,'leader',rows[0]['team'],rows[0]['impact']);print('Boston:',next(r for r in rows if r['code']=='BOS'))
if __name__=='__main__':main()
