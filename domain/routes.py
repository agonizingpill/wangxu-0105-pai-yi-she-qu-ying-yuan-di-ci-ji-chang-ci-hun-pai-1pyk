"""Plan consecutive cinema visits around availability, rehearsal proof and walking time.

A route is the ordered list of published screenings one guest intends to attend back to
back.  Every session must fit one declared availability window, carry current rehearsal
evidence and audience-safe conditions, and a change of room must leave the measured
walking time.  Choosing sessions by recommendation rank alone ignores the gaps between
them, so the itinerary is chained by clock time.

Amending a route only rearranges sessions the guest has not entered yet.  Entry is
evidenced by a checked ticket: checked stops stay exactly where they are and the rest
of the day is replanned from the venue and time the guest reported leaving.  Untouched
future sessions carry a retention bonus and named films carry a request bonus, so
replanning changes as little as possible.  Ticket checks and the replan share one
transaction: a verified session stays, a session the amendment drops refuses its
ticket, and a retried request never records a check twice.  Every dropped session is
kept with its reason so a read can flag what was replaced.
"""
from hashlib import sha256
import json

from runtime.dispatch import canonical
from runtime.errors import BusinessError

from domain import audience, curation, programming, sensory_review
from domain.input import code, integer, require_row, transition, value

DEFAULT_WALK=180
STOP_BASE=1000
RETAIN_BONUS=6000
REQUEST_BONUS=2500


def route_row(conn,key):
    return require_row(conn.execute("SELECT * FROM audience_routes WHERE code=?",(key,)).fetchone(),
                       "Viewing route not found")


def stops(conn,route,version):
    return [dict(row) for row in conn.execute(
        """
        SELECT r.*,e.film,f.title,f.theme FROM route_stops r
        JOIN event_showings e ON e.code=r.showing
        JOIN licensed_films f ON f.code=e.film
        WHERE r.route=? AND r.version=? ORDER BY r.seq
        """,(route,version),
    )]


def requested_films(conn,route):
    return [row["film"] for row in conn.execute(
        "SELECT film FROM route_requests WHERE route=? ORDER BY film",(route,),
    )]


def admission(conn,route,showing):
    return conn.execute("SELECT * FROM route_admissions WHERE route=? AND showing=?",
                        (route,showing)).fetchone()


def replacements(conn,route,version):
    return [dict(row) for row in conn.execute(
        """
        SELECT showing,showing_version,film,title,venue,starts,ends,reason FROM route_replacements
        WHERE route=? AND version=? ORDER BY starts,showing
        """,(route,version),
    )]


def walk_time(conn,from_venue,to_venue):
    """Seconds needed to change rooms; undeclared pairs use a conservative default."""
    if not from_venue or not to_venue or from_venue==to_venue:
        return 0
    row=conn.execute("SELECT seconds FROM cinema_walks WHERE from_venue=? AND to_venue=?",
                     (from_venue,to_venue)).fetchone()
    return row["seconds"] if row else DEFAULT_WALK


def _store_walk(conn,here,there,seconds):
    conn.execute(
        """
        INSERT INTO cinema_walks(from_venue,to_venue,seconds) VALUES(?,?,?)
        ON CONFLICT(from_venue,to_venue) DO UPDATE SET seconds=excluded.seconds
        """,(here,there,seconds),
    )


def set_walk(conn,data):
    here=programming.hall(conn,code(data,"from_venue"))
    there=programming.hall(conn,code(data,"to_venue"))
    seconds=integer(data,"seconds",maximum=3600)
    _store_walk(conn,here["code"],there["code"],seconds)
    transition(conn,f"{here['code']}>{there['code']}","walk-time",str(seconds))
    return {"from_venue":here["code"],"to_venue":there["code"],"seconds":seconds}


def walk_set(conn,data):
    """Optional bundled walk corrections inside one amendment transaction."""
    raw=data.get("walks")
    if raw is None:
        return None
    if not isinstance(raw,list) or not 1<=len(raw)<=40:
        raise BusinessError("walks must have one to 40 entries",400)
    result={}
    for item in raw:
        if not isinstance(item,dict):
            raise BusinessError("Walking entries must be objects",400)
        here=programming.hall(conn,code(item,"from_venue"))["code"]
        there=programming.hall(conn,code(item,"to_venue"))["code"]
        seconds=integer(item,"seconds",maximum=3600)
        if (here,there) in result:
            raise BusinessError("A walking pair may be declared only once")
        result[(here,there)]=seconds
    return result


def walking_times(conn,data):
    """Declared pairs plus the conservative default every other room change uses."""
    pairs=[{"from_venue":row["from_venue"],"to_venue":row["to_venue"],"seconds":row["seconds"],
            "declared":True} for row in conn.execute(
        "SELECT from_venue,to_venue,seconds FROM cinema_walks ORDER BY from_venue,to_venue")]
    known={(item["from_venue"],item["to_venue"]) for item in pairs}
    halls=[row["code"] for row in conn.execute("SELECT code FROM cinema_halls ORDER BY code")]
    for here in halls:
        for there in halls:
            if here!=there and (here,there) not in known:
                pairs.append({"from_venue":here,"to_venue":there,"seconds":DEFAULT_WALK,
                              "declared":False})
    return {"pairs":sorted(pairs,key=lambda item:(item["from_venue"],item["to_venue"]))}


def film_set(conn,data):
    raw=data.get("films")
    if raw is None:
        return None
    if not isinstance(raw,list) or not 1<=len(raw)<=15:
        raise BusinessError("films must have one to 15 entries",400)
    result=set()
    for item in raw:
        result.add(programming.film(conn,value({"film":item},"film"))["code"])
    return result


def candidates(conn,profile,moment,requested,retained):
    """Every currently verified future session with its planning value."""
    available,_blocked,_history=curation.options(conn,profile,moment)
    result=[]
    for option in available:
        asset=conn.execute("SELECT film FROM event_showings WHERE code=?",(option["showing"],)).fetchone()
        keeps=(option["showing"],option["version"]) in retained
        asked=asset["film"] in requested
        result.append({
            **option,
            "film":asset["film"],
            "requested":asked,
            "retained":keeps,
            "value":STOP_BASE+int(round(option["score"]*1000))
                     +(REQUEST_BONUS if asked else 0)+(RETAIN_BONUS if keeps else 0),
        })
    return result


def reachable(conn,venue,moment,item):
    """True when a guest leaving ``venue`` at ``moment`` is seated before ``item`` starts."""
    if item["starts"]<moment:
        return False
    if not venue or item["venue"]==venue:
        return True
    return item["starts"]>=moment+walk_time(conn,venue,item["venue"])


def _chain(conn,anchor_venue,anchor_time,limit,pool):
    """Highest-valued chain of at most ``limit`` sessions after the anchor, by clock time."""
    if limit<=0 or not pool:
        return []
    ordered=sorted(pool,key=lambda item:(item["starts"],item["showing"]))
    layers=[{} for _ in range(limit+1)]
    for after_index,after in enumerate(ordered):
        if reachable(conn,anchor_venue,anchor_time or 0,after):
            layers[1][after_index]=(after["value"],(after_index,))
        for count in range(1,limit):
            for before_index,(total,path) in list(layers[count].items()):
                before=ordered[before_index]
                if before_index==after_index or after["starts"]<before["ends"]:
                    continue
                if not reachable(conn,before["venue"],before["ends"],after):
                    continue
                trial=(total+after["value"],path+(after_index,))
                kept=layers[count+1].get(after_index)
                if kept is None or trial[0]>kept[0] or (
                        trial[0]==kept[0] and _path_key(ordered,trial[1])<_path_key(ordered,kept[1])):
                    layers[count+1][after_index]=trial
    best=None
    for count in range(1,limit+1):
        for index,(total,path) in layers[count].items():
            entry=(total,-ordered[index]["ends"],-len(path),_path_key(ordered,path))
            if best is None or _better(entry,best[0]):
                best=(entry,path)
    return [ordered[index] for index in best[1]] if best else []


def plan(conn,profile,pool,anchor_venue,anchor_time,limit):
    """Best chain that keeps every session inside one declared availability window."""
    best=None
    for interval in profile["intervals"]:
        opens,closes=interval["opens"],interval["closes"]
        if (anchor_time or 0)>=closes:
            continue
        inside=[item for item in pool if opens<=item["starts"] and item["ends"]<=closes]
        base=max(anchor_time or 0,opens)
        found=_chain(conn,anchor_venue,base,limit,inside)
        if not found:
            continue
        entry=(sum(item["value"] for item in found),-found[-1]["ends"],-len(found),
               tuple((item["starts"],item["showing"]) for item in found))
        if best is None or _better(entry,best[0]):
            best=(entry,found)
    return best[1] if best else []


def _better(left,right):
    """Prefer higher value, then an earlier finish, then a shorter, then stable identifiers."""
    if left[0]!=right[0]:
        return left[0]>right[0]
    if left[1]!=right[1]:
        return left[1]>right[1]
    if left[2]!=right[2]:
        return left[2]>right[2]
    return left[3]<right[3]


def _path_key(pool,path):
    return tuple((pool[index]["starts"],pool[index]["showing"]) for index in path)


def _insert_stops(conn,route,version,items):
    conn.executemany(
        """
        INSERT INTO route_stops(route,version,seq,showing,showing_version,venue,starts,ends,sensory_ref,retained)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        [(route,version,item["seq"],item["showing"],item["version"],item["venue"],item["starts"],
          item["ends"],item["sensory_ref"],item.get("retained",0)) for item in items],
    )


def _store_requests(conn,route,films):
    conn.execute("DELETE FROM route_requests WHERE route=?",(route,))
    conn.executemany("INSERT INTO route_requests(route,film) VALUES(?,?)",
                     [(route,film) for film in sorted(films)])


def _card(conn,key,version,moment,extra=None):
    current=route_row(conn,key)
    requested=set(requested_films(conn,key))
    previous_venue=current["start_venue"]
    out=[]
    for item in stops(conn,key,version):
        out.append({
            "seq":item["seq"],"showing":item["showing"],"version":item["showing_version"],
            "film":item["film"],"title":item["title"],"theme":item["theme"],"venue":item["venue"],
            "starts":item["starts"],"ends":item["ends"],"sensory_ref":item["sensory_ref"],
            "validated":admission(conn,key,item["showing"]) is not None,
            "retained":bool(item["retained"]),"requested":item["film"] in requested,
            "walk_before":walk_time(conn,previous_venue,item["venue"]),
        })
        previous_venue=item["venue"]
    result={"route":key,"audience":current["audience"],"as_of":moment,"version":version,
            "state":current["state"],"max_stops":current["max_stops"],
            "start_venue":current["start_venue"],"start_time":current["start_time"],
            "requested_films":sorted(requested),"stops":out,
            "replaced":replacements(conn,key,version)}
    if extra:
        result.update(extra)
    return result


def _admission_entries(data):
    raw=data.get("admissions",[])
    if raw is None:
        return []
    if not isinstance(raw,list) or len(raw)>20:
        raise BusinessError("admissions must have zero to 20 entries",400)
    return raw


def _screenable(conn,stop,moment):
    """Reason the checked stop can still be screened as the guest expects, or None."""
    recorded=programming.show(conn,stop["showing"])
    if recorded["state"]!="open" or recorded["active"]!=stop["showing_version"]:
        return "revision_changed"
    try:
        config=programming.revision(conn,stop["showing"],stop["showing_version"])
        programming.authorize(conn,config["permit"],recorded,config)
        sensory_review.proof_for(conn,config,moment)
    except BusinessError:
        return "permission_or_rehearsal_invalid"
    return None


def _walk_conflict(conn,checked):
    """First pair of checked stops whose reported changeover is too short."""
    ordered=sorted(checked,key=lambda item:(item["starts"],item["showing"]))
    for before,after in zip(ordered,ordered[1:]):
        leave=before.get("reported_venue") or before["venue"]
        leaves_at=before.get("reported_at") or before["ends"]
        if after["starts"]<leaves_at or not reachable(conn,leave,leaves_at,after):
            return before,after
    return None


def _evaluate_admission(conn,route,current,entry,moment,checked):
    """Check one submitted ticket; entry is never recorded twice and never for a dropped stop."""
    if not isinstance(entry,dict):
        raise BusinessError("Admission entries must be objects",400)
    showing=code(entry,"showing")
    stop=next((item for item in current if item["showing"]==showing),None)
    if stop is None:
        return None,{"showing":showing,"reason":"replaced"}
    ticket=code(entry,"ticket")
    at=integer(entry,"checked_at")
    present=admission(conn,route,showing)
    if present:
        if present["ticket"]!=ticket:
            return None,{"showing":showing,"reason":"ticket_already_used"}
        return {"showing":showing,"ticket":ticket,"checked_at":present["checked_at"],
                "version":present["showing_version"],"reported_venue":present["reported_venue"],
                "reported_at":present["reported_at"],"duplicate":True},None
    if at>moment:
        return None,{"showing":showing,"reason":"checked_after_amendment"}
    if at<stop["starts"]:
        return None,{"showing":showing,"reason":"not_entered"}
    if conn.execute("SELECT 1 FROM route_admissions WHERE ticket=?",(ticket,)).fetchone():
        return None,{"showing":showing,"reason":"ticket_already_used"}
    problem=_screenable(conn,stop,moment)
    if problem:
        return None,{"showing":showing,"reason":problem}
    venue=programming.hall(conn,code(entry,"reported_venue"))["code"] if "reported_venue" in entry else stop["venue"]
    when=integer(entry,"reported_at") if "reported_at" in entry else max(at,stop["ends"])
    if when<at:
        raise BusinessError("Reported exit must not precede the ticket check")
    candidate={**stop,"reported_venue":venue,"reported_at":when}
    if _walk_conflict(conn,list(checked)+[candidate]) is not None:
        return None,{"showing":showing,"reason":"walking_time_conflict"}
    return {"showing":showing,"ticket":ticket,"checked_at":at,"version":stop["showing_version"],
            "reported_venue":venue,"reported_at":when,"stop":stop},None


def _write_admissions(conn,route,records):
    fresh=[item for item in records if not item.get("duplicate")]
    if not fresh:
        return
    conn.executemany(
        """
        INSERT INTO route_admissions(route,showing,showing_version,ticket,checked_at,reported_venue,reported_at)
        VALUES(?,?,?,?,?,?,?)
        """,
        [(route,item["showing"],item["version"],item["ticket"],item["checked_at"],
          item["reported_venue"],item["reported_at"]) for item in fresh],
    )


def create(conn,data):
    key=code(data,"route")
    if conn.execute("SELECT 1 FROM audience_routes WHERE code=?",(key,)).fetchone():
        raise BusinessError("Viewing route already exists")
    guest=code(data,"audience")
    profile=audience.active(conn,guest)
    moment=integer(data,"as_of")
    limit=integer(data,"max_stops",minimum=1,maximum=15)
    start_venue=programming.hall(conn,code(data,"start_venue"))["code"] if "start_venue" in data else None
    start_time=integer(data,"start_time") if "start_time" in data else (
        profile["intervals"][0]["opens"] if profile["intervals"] else 0)
    requested=film_set(conn,data) or set()
    pool=candidates(conn,profile,moment,requested,set())
    chosen=plan(conn,profile,pool,start_venue,start_time,limit)
    if not chosen:
        raise BusinessError("No verified showing fits the audience's consecutive route")
    rows=[{"seq":seq,"showing":item["showing"],"version":item["version"],
           "venue":item["venue"],"starts":item["starts"],"ends":item["ends"],
           "sensory_ref":item["sensory_ref"],"retained":0}
          for seq,item in enumerate(chosen,start=1)]
    conn.execute(
        """
        INSERT INTO audience_routes(code,audience,as_of,version,state,max_stops,start_venue,start_time)
        VALUES(?,?,?,1,'open',?,?,?)
        """,(key,guest,moment,limit,start_venue,start_time),
    )
    _store_requests(conn,key,requested)
    _insert_stops(conn,key,1,rows)
    transition(conn,key,"route-opened",str(limit))
    return _card(conn,key,1,moment)


def _checked_stops(conn,route,current):
    """Stops with recorded tickets, carrying the reported venue and exit time."""
    checked=[]
    for item in current:
        mark=admission(conn,route,item["showing"])
        if mark:
            checked.append({**item,"reported_venue":mark["reported_venue"],
                            "reported_at":mark["reported_at"]})
    return checked


def _anchor(checked,start_venue,start_time,moment):
    """Actual venue and clock time the rest of the route starts from."""
    if not checked:
        return start_venue,max(start_time or 0,moment)
    last=max(checked,key=lambda item:(item["reported_at"],item["starts"],item["showing"]))
    return last["reported_venue"],max(last["reported_at"],moment)


def amend(conn,data):
    key=code(data,"route")
    expected=integer(data,"version",minimum=1)
    moment=integer(data,"as_of")
    digest=sha256(canonical({**data,"version":expected}).encode()).hexdigest()
    stored=_replay(conn,key,expected,digest)
    if stored is not None:
        return stored
    current=route_row(conn,key)
    if current["state"]!="open":
        raise BusinessError("A closed viewing route cannot be amended")
    if current["version"]!=expected:
        raise BusinessError("Route version changed; refresh before amending")
    profile=audience.active(conn,current["audience"])
    current_stops=stops(conn,key,expected)
    fresh_walks=walk_set(conn,data)
    supplied=film_set(conn,data)
    requested=set(supplied) if supplied is not None else set(requested_films(conn,key))

    checked=_checked_stops(conn,key,current_stops)
    accepted=[]
    refused=[]
    for entry in _admission_entries(data):
        record,problem=_evaluate_admission(conn,key,current_stops,entry,moment,checked)
        if problem:
            refused.append(problem)
        else:
            accepted.append(record)
            if not record.get("duplicate"):
                checked=[{**record["stop"],"reported_venue":record["reported_venue"],
                          "reported_at":record["reported_at"]}]+checked

    if fresh_walks:
        for (here,there),seconds in fresh_walks.items():
            _store_walk(conn,here,there,seconds)
    checked_shows={item["showing"] for item in checked}
    frozen=[item for item in current_stops if item["showing"] in checked_shows]
    capacity=current["max_stops"]-len(frozen)
    anchor_venue,anchor_time=_anchor(checked,current["start_venue"],current["start_time"],moment)

    retained={(item["showing"],item["showing_version"]) for item in current_stops
              if item["showing"] not in checked_shows and item["starts"]>=anchor_time}
    pool=candidates(conn,profile,moment,requested,retained)
    pool=[item for item in pool if item["showing"] not in checked_shows]
    chosen=plan(conn,profile,pool,anchor_venue,anchor_time,capacity)

    rows=[{"seq":0,"showing":item["showing"],"version":item["showing_version"],
           "venue":item["venue"],"starts":item["starts"],"ends":item["ends"],
           "sensory_ref":item["sensory_ref"],"retained":1}
          for item in sorted(frozen,key=lambda item:(item["starts"],item["showing"]))]
    for item in chosen:
        rows.append({"seq":0,"showing":item["showing"],"version":item["version"],
                     "venue":item["venue"],"starts":item["starts"],"ends":item["ends"],
                     "sensory_ref":item["sensory_ref"],
                     "retained":1 if item["retained"] else 0})
    rows.sort(key=lambda item:(item["starts"],item["showing"]))
    for index,item in enumerate(rows,start=1):
        item["seq"]=index

    version=expected+1
    conn.execute("UPDATE audience_routes SET version=? WHERE code=?",(version,key))
    _store_requests(conn,key,requested)
    _insert_stops(conn,key,version,rows)
    displaced=_displaced(conn,key,current_stops,rows,moment,anchor_venue,anchor_time,checked)
    conn.executemany(
        """
        INSERT INTO route_replacements(route,version,showing,showing_version,film,title,venue,starts,ends,reason)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        [(key,version,item["showing"],item["showing_version"],item["film"],item["title"],item["venue"],
          item["starts"],item["ends"],item["reason"]) for item in displaced],
    )
    _write_admissions(conn,key,accepted)
    transition(conn,key,"route-amended",str(version))
    result=_card(conn,key,version,moment,{
        "previous_version":expected,
        "admissions":[{"showing":item["showing"],"ticket":item["ticket"],"checked_at":item["checked_at"],
                       "duplicate":bool(item.get("duplicate"))} for item in accepted],
        "refused":refused,
    })
    conn.execute("INSERT INTO route_amendments VALUES(?,?,?,?,?)",
                 (key,expected,digest,version,canonical(result)))
    return result


def _displaced(conn,route,old,new,moment,anchor_venue,anchor_time,checked):
    kept={(item["showing"],item["version"]) for item in new}
    checked_shows={item["showing"] for item in checked}
    result=[]
    for item in old:
        if (item["showing"],item["showing_version"]) in kept:
            continue
        result.append({**item,"reason":_reason(conn,item,new,checked_shows,moment,
                                               anchor_venue,anchor_time)})
    return result


def _reason(conn,item,new,checked_shows,moment,anchor_venue,anchor_time):
    """Why a stop from the previous sheet is absent from the amended one."""
    if item["showing"] in {row["showing"] for row in new}:
        return "revision_changed"
    recorded=programming.show(conn,item["showing"])
    if recorded["state"]!="open" or recorded["active"]!=item["showing_version"]:
        return "revision_changed"
    if item["starts"]<=moment:
        return "already_started"
    problem=_screenable(conn,item,moment)
    if problem:
        return problem
    if not reachable(conn,anchor_venue,anchor_time or 0,item):
        return "walking_time_conflict"
    if item["showing"] in checked_shows:
        return "already_started"
    return "route_replanned"


def _replay(conn,key,expected,digest):
    row=conn.execute(
        "SELECT result FROM route_amendments WHERE route=? AND expected_version=? AND digest=?",
        (key,expected,digest),
    ).fetchone()
    return json.loads(row["result"]) if row else None


def admit(conn,data):
    key=code(data,"route")
    moment=integer(data,"as_of")
    current=route_row(conn,key)
    if current["state"]!="open":
        raise BusinessError("A closed viewing route cannot admit tickets")
    if "version" in data and integer(data,"version",minimum=1)!=current["version"]:
        raise BusinessError("Route version changed; refresh before checking tickets")
    checked=_checked_stops(conn,key,stops(conn,key,current["version"]))
    record,problem=_evaluate_admission(conn,key,stops(conn,key,current["version"]),data,moment,checked)
    if problem:
        raise BusinessError("Ticket cannot be validated: "+problem["reason"].replace("_"," "))
    if not record.get("duplicate"):
        _write_admissions(conn,key,[record])
        transition(conn,key,"ticket-checked",record["ticket"])
    return {"route":key,"version":current["version"],"showing":record["showing"],
            "ticket":record["ticket"],"checked_at":record["checked_at"],
            "reported_venue":record["reported_venue"],"reported_at":record["reported_at"],
            "duplicate":bool(record.get("duplicate"))}


def close(conn,data):
    key=code(data,"route")
    current=route_row(conn,key)
    if current["state"]!="open":
        raise BusinessError("Viewing route is already closed")
    reason=value(data,"reason",minimum=5)
    conn.execute("UPDATE audience_routes SET state='closed',version=version+1 WHERE code=?",(key,))
    transition(conn,key,"route-closed",reason)
    return {"route":key,"state":"closed"}


def _live_reasons(conn,item,profile,moment):
    recorded=programming.show(conn,item["showing"])
    if recorded["state"]!="open" or recorded["active"]!=item["showing_version"]:
        return "revision_changed"
    config=programming.revision(conn,item["showing"],item["showing_version"])
    if config["starts"]<moment:
        return "already_started"
    try:
        programming.authorize(conn,config["permit"],recorded,config)
        proof=sensory_review.proof_for(conn,config,moment)
    except BusinessError:
        return "permission_or_rehearsal_invalid"
    if proof["code"]!=item["sensory_ref"]:
        return "rehearsal_replaced"
    if not audience.time_fit(profile,config) or sensory_review.eligible_for_audience(config,proof,profile):
        return "audience_constraints_changed"
    return None


def _stop_view(item,requested,validated):
    return {"seq":item["seq"],"showing":item["showing"],"version":item["showing_version"],
            "film":item["film"],"title":item["title"],"theme":item["theme"],"venue":item["venue"],
            "starts":item["starts"],"ends":item["ends"],"sensory_ref":item["sensory_ref"],
            "requested":item["film"] in requested,"validated":validated}


def visible(conn,data):
    key=code(data,"route")
    moment=integer(data,"as_of")
    current=route_row(conn,key)
    if current["state"]!="open":
        raise BusinessError("This viewing route is no longer open")
    profile=audience.active(conn,current["audience"])
    requested=set(requested_films(conn,key))
    permitted=[]
    suppressed=[]
    for item in stops(conn,key,current["version"]):
        if admission(conn,key,item["showing"]):
            permitted.append(_stop_view(item,requested,True))
            continue
        reason=_live_reasons(conn,item,profile,moment)
        if reason:
            suppressed.append({"showing":item["showing"],"version":item["showing_version"],"reason":reason})
        else:
            permitted.append(_stop_view(item,requested,False))
    return {"route":key,"audience":current["audience"],"version":current["version"],"as_of":moment,
            "stops":permitted,"suppressed":suppressed,
            "replaced":replacements(conn,key,current["version"]),
            "status":"active" if permitted else "hold"}


def describe(conn,data):
    key=code(data,"route")
    moment=integer(data,"as_of")
    current=route_row(conn,key)
    card=_card(conn,key,current["version"],moment)
    card["admissions"]=[dict(row) for row in conn.execute(
        "SELECT showing,ticket,checked_at,reported_venue,reported_at FROM route_admissions "
        "WHERE route=? ORDER BY checked_at,showing",(key,),
    )]
    return card


def board(conn,data):
    moment=integer(data,"as_of")
    items=[]
    for row in conn.execute("SELECT * FROM audience_routes ORDER BY code"):
        items.append({"route":row["code"],"audience":row["audience"],"version":row["version"],
                      "state":row["state"],"max_stops":row["max_stops"],
                      "stops":len(stops(conn,row["code"],row["version"])),
                      "replaced":len(replacements(conn,row["code"],row["version"]))})
    return {"as_of":moment,"routes":items}
