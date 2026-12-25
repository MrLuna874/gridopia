"""How long each project and machine was busy.

The database itself writes a row when a job starts and closes it when the job stops, for whatever reason: finished, failed,
cancelled, moved to another machine or paused. So every try counts, and the hours stay when old jobs are deleted.
"""
import time

GAP = 30   # seconds. A machine that was silent for longer is only counted up to its last report
NOW = "((julianday('now')-2440587.5)*86400.0)"
TABLE = '''
create table worked(id integer primary key, job int, project text, label text, machine text, began real, seen real, ended real);
create index worked_job on worked(job);
create index worked_ended on worked(ended);
'''
# slots=0 is a job that mostly waits for other jobs, so it keeps nothing busy.
BUSY = "{0}.state='run' and coalesce({0}.held,0)=0 and {0}.slots>0 and {0}.machine is not null"
ON, WAS = BUSY.format('new'), BUSY.format('old')
SAME = 'old.machine is new.machine and old.tries is new.tries'
STOP = f"update worked set ended=case when {NOW}-seen>{GAP} then seen else {NOW} end where job=old.id and ended is null;"
TRIGGERS = {
    'worked_stop': f'before update on jobs when {WAS} and not ({ON} and {SAME}) begin {STOP} end',
    'worked_gone': f'before delete on jobs when {WAS} begin {STOP} end',
    'worked_start': f'after update on jobs when {ON} and not ({WAS} and {SAME}) begin '
                    f'insert into worked(job,project,label,machine,began,seen) values(new.id,new.project,new.label,new.machine,{NOW},{NOW}); end',
    'worked_name': 'after update of id on machines when old.id!=new.id begin update worked set machine=new.id where machine=old.id; end',
}


class Span:
    """Adds up stretches of time in the order they began, counting any overlap once."""
    def __init__(self):
        self.secs, self.till = 0, 0

    def add(self, a, b):
        self.secs += max(0, b - max(a, self.till))
        self.till = max(self.till, b)


class Hours:
    def __init__(self, f):
        self.f = f
        if not f.one("select 1 from sqlite_master where name='worked'"):
            f.db.executescript(TABLE)
            # What the jobs still on record can tell about earlier work: their last try, with the time to send its files.
            n = f.run("""insert into worked(job,project,label,machine,began,seen,ended) select id,project,label,machine,started,finished,finished from jobs
                where state in('done','failed','cancelled') and machine is not null and slots>0 and finished>started""").rowcount
            f.run("insert into worked(job,project,label,machine,began,seen) select id,project,label,machine,started,? from jobs where state='run' and coalesce(held,0)=0 and slots>0 and machine is not null", time.time())
            if n:
                f.run("insert or replace into settings values('hours_from',?)", str(time.time()))
        for name, what in TRIGGERS.items():
            f.run(f'drop trigger if exists {name}')
            f.run(f'create trigger {name} {what}')

    def alive(self, job, machine, now):
        """The machine just said it is still working on this job."""
        self.f.run('update worked set seen=? where job=? and machine=? and ended is null', now, job, machine)

    def forget(self, project):
        """The project is gone, but its time still belongs to the machines."""
        self.f.run("update worked set project='',label='' where project=?", project)

    def tally(self, days):
        """Busy seconds by machine and project over the last days, or since the first job if days is 0."""
        now = time.time()
        first = self.f.one('select min(began) t from worked')['t'] or now
        start = max(first, now - days * 86400) if days else first
        ms, ps, ls, on, jobs = {}, {}, {}, {}, {}
        for r in self.f.all('select job,project,label,machine,began,seen,ended from worked where ended is null or ended>? order by began', start):
            a, b = max(r['began'], start), r['ended'] or (now if now - r['seen'] <= GAP else r['seen'])
            if b <= a:
                continue
            m, p = r['machine'], r['project']
            ms.setdefault(m, Span()).add(a, b)
            on.setdefault((p, m), Span()).add(a, b)
            ls.setdefault((p, r['label'], m), Span()).add(a, b)
            jobs.setdefault(p, set()).add(r['job'])
        for (p, m), s in on.items():
            ps.setdefault(p, {})[m] = round(s.secs, 1)
        parts = {}
        for (p, l, m), s in ls.items():
            if l:
                parts.setdefault(p, {}).setdefault(l, {})[m] = round(s.secs, 1)
        top = lambda d: sorted(({'id': k, 'secs': round(sum(v.values()), 1), 'on': v} for k, v in d.items()), key=lambda x: -x['secs'])
        since = self.f.one("select v from settings where k='hours_from'")
        return {'since': start, 'now': now, 'guess': float(since['v']) if since and float(since['v']) > start else 0,
                'machines': sorted(({'id': m, 'secs': round(s.secs, 1)} for m, s in ms.items()), key=lambda x: -x['secs']),
                'projects': [{**p, 'jobs': len(jobs[p['id']]), 'parts': top(parts.get(p['id'], {}))} for p in top(ps)]}
