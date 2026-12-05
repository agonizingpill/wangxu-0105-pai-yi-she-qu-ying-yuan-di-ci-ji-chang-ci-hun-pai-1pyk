-- Consecutive viewing routes: walking times between rooms, the guest's route
-- sheet, its revisions, ticket checks and the sessions an amendment replaced.
CREATE TABLE cinema_walks(
  from_venue TEXT NOT NULL REFERENCES cinema_halls(code),
  to_venue TEXT NOT NULL REFERENCES cinema_halls(code),
  seconds INTEGER NOT NULL CHECK(seconds BETWEEN 0 AND 3600),
  PRIMARY KEY(from_venue,to_venue)
);

CREATE TABLE audience_routes(
  code TEXT PRIMARY KEY,
  audience TEXT NOT NULL REFERENCES audience_profiles(code),
  as_of INTEGER NOT NULL,
  version INTEGER NOT NULL CHECK(version>0),
  state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','closed')),
  max_stops INTEGER NOT NULL CHECK(max_stops BETWEEN 1 AND 15),
  start_venue TEXT REFERENCES cinema_halls(code),
  start_time INTEGER
);

CREATE TABLE route_stops(
  route TEXT NOT NULL REFERENCES audience_routes(code),
  version INTEGER NOT NULL,
  seq INTEGER NOT NULL CHECK(seq>0),
  showing TEXT NOT NULL REFERENCES event_showings(code),
  showing_version INTEGER NOT NULL,
  venue TEXT NOT NULL REFERENCES cinema_halls(code),
  starts INTEGER NOT NULL,
  ends INTEGER NOT NULL CHECK(ends>starts),
  sensory_ref TEXT NOT NULL REFERENCES sensory_rechecks(code),
  retained INTEGER NOT NULL DEFAULT 0 CHECK(retained IN (0,1)),
  PRIMARY KEY(route,version,seq),
  FOREIGN KEY(showing,showing_version) REFERENCES showing_revisions(showing,version)
);

CREATE TABLE route_requests(
  route TEXT NOT NULL REFERENCES audience_routes(code),
  film TEXT NOT NULL REFERENCES licensed_films(code),
  PRIMARY KEY(route,film)
);

CREATE TABLE route_admissions(
  route TEXT NOT NULL REFERENCES audience_routes(code),
  showing TEXT NOT NULL REFERENCES event_showings(code),
  showing_version INTEGER NOT NULL,
  ticket TEXT NOT NULL UNIQUE,
  checked_at INTEGER NOT NULL,
  reported_venue TEXT NOT NULL REFERENCES cinema_halls(code),
  reported_at INTEGER NOT NULL,
  PRIMARY KEY(route,showing),
  FOREIGN KEY(showing,showing_version) REFERENCES showing_revisions(showing,version)
);

CREATE TABLE route_amendments(
  route TEXT NOT NULL REFERENCES audience_routes(code),
  expected_version INTEGER NOT NULL,
  digest TEXT NOT NULL,
  applied_version INTEGER NOT NULL,
  result TEXT NOT NULL,
  PRIMARY KEY(route,expected_version,digest)
);

CREATE TABLE route_replacements(
  route TEXT NOT NULL REFERENCES audience_routes(code),
  version INTEGER NOT NULL,
  showing TEXT NOT NULL REFERENCES event_showings(code),
  showing_version INTEGER NOT NULL,
  film TEXT NOT NULL REFERENCES licensed_films(code),
  title TEXT NOT NULL,
  venue TEXT NOT NULL REFERENCES cinema_halls(code),
  starts INTEGER NOT NULL,
  ends INTEGER NOT NULL,
  reason TEXT NOT NULL,
  PRIMARY KEY(route,version,showing),
  FOREIGN KEY(showing,showing_version) REFERENCES showing_revisions(showing,version)
);
