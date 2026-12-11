-- A copy of the database never talks to Tally until someone switches it on there.
UPDATE ti_tally_connection SET paused = true, enabled_db = NULL;
