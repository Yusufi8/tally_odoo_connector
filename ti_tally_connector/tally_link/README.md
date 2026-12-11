# Tally Link (helper on the Tally PC)

Carries Odoo's requests to TallyPrime on the same PC and brings the replies back. All rules stay in Odoo
(`ti_tally_connector`); Tally's port 9000 stays closed to the office network. Standard Python, nothing else.

## Set up (once)

1. **Tally**: F1 Help > Settings > Connectivity > Client/Server configuration: *TallyPrime acts as* Server
   (or Both), *Port* 9000. Keep the company open (the connection is locked to its name and Tally ID).
2. **Odoo**: a login for the helper (for example `tally.link`) with only the group
   *Tally Link helper (technical login)* and the company; in its Preferences > Account Security make an
   **API key**. Note the **Connection No.** on Tally > Settings > Connections.
3. **Tally PC**: install Python 3 (python.org, "Add to PATH"), copy this folder, copy
   `tally_link.ini.example` to `tally_link.ini` and fill it in.
4. Check: `python tally_link.py tally_link.ini --check` must say "Odoo: signed in" and "Tally: answering".
5. Run: `python tally_link.py tally_link.ini`. To start it with Windows, add a Task Scheduler task
   "At log on" running `pythonw tally_link.py tally_link.ini` in this folder.

## What it does

Every 15 seconds: asks Odoo for waiting requests, posts each to `http://localhost:9000`, gives the reply
back. If Tally is closed, Odoo keeps the requests and shows "Tally is not answering"; nothing is lost.
If the helper stops, Odoo shows "The Tally Link helper is not running" after a few minutes.
