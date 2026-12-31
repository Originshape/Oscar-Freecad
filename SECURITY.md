# Security

Report vulnerabilities privately to hello@originshape.design (or through a GitHub private security advisory),
not in public issues. We reply within five working days.

| Version | Gets security fixes |
|---|---|
| 0.3.x, the latest release | Yes |
| Older | No: update to the latest release |

What Oscar can do on your machine, and how it is limited:

- **Python scripts written by the model are off by default.** `execute_code`, `execute_code_async` and
  `execute_code_headless` run scripts the model writes, with your user rights, and file access from those scripts is not
  restricted. They are not offered to the model until you turn on *Let Oscar run Python scripts it writes* in Settings >
  Scripts. Even then Oscar shows you every script in full before it runs and asks about each one (*Run* or *Don't run*),
  at this computer only: the OriginShape website can't answer. No answer covers the scripts that follow. Characters you
  can't see on screen, which could disguise what a script does, are written out. Nobody can answer that dialog in a
  console session, so scripts are refused there. Read a script before you run it, and keep backups of important files.
  `OSCAR_ALLOW_CODE=1` runs scripts without asking in a console session only (tests and unattended runs); with FreeCAD's
  window open it does nothing.
- **Files the model picks are asked about.** `import_file`, `import_reference_part`, `save_document` and `export_model` show
  you the full path (links followed, characters you can't see written out) and wait for your yes before they touch a file
  whose path the model chose. So do `create_object` and `edit_object` when a property names a file or folder, because
  FreeCAD reads or writes it (for example the file of a STEP import or a mesh export object); an expression can't set such a
  property. A yes covers that path, for that use, until the turn ends. There is no question for files you attached to the
  chat, files in the chat's own project folder, and downloads you allowed, nor when you replay a project's recorded steps.
  Without a window nobody can answer, so the file is refused (`OSCAR_ALLOW_CODE=1`, above, allows it in a console session).
  Scripts are not limited this way: they are approved as a whole.
- **Network access is asked for.** Oscar's download and web tools, and scripts it runs, may reach the network only
  after you allow it (once for the turn, or always for one tool and host). Saved permissions can be removed in
  Settings. For scripts the check also covers threads a script starts, callbacks it leaves behind, host name lookups,
  other programs it starts, and the separate process of `execute_code_headless`; imports that could get around the
  check (computed module names, Qt networking, `ctypes`, `multiprocessing`) are asked about before the script runs.
  This is a safeguard, not a sandbox: code written to get around it can.
- **Nothing goes to a remote AI service before you allow it in FreeCAD.** Oscar names the service and every kind of data it
  sends there: your messages, the chat and the project's notes; names, dimensions, parameters, positions and materials in
  your documents; pictures of the 3D view that Oscar takes by itself; the files you attach; file names and paths; scripts,
  their output and error messages; what it read on the web; and the API key for that service. With an OriginShape account it
  goes to OriginShape's server, which forwards it to the AI model, and the question adds the sign-in and this computer's
  name, versions and operating system, your AI model settings (never a key) and ratings, and has a box for the copy of
  your chats (next point); connecting to the workspace is asked about separately. *Don't allow* is the default. The answer is kept per
  address (scheme, host and port) in `oscar_settings.json`, and Oscar asks again when the address or the kinds of data
  change. The check sits in front of the requests themselves (chat, Test connection, model lists, metadata, sign-in,
  account, sync, workspace, update check), so a request nobody asked about is refused, not sent. Settings > Tools &
  permissions > AI services takes an answer back; a turn that is already running finishes first, and signing out still
  tells the server to end the sign-in.
- **OriginShape keeps a copy of your FreeCAD chats only if you share them.** The box *Share a copy of my chats with
  OriginShape* in that question starts unticked, and the account works without it. While
  it is on and you are signed in to an account that accepted the current Terms, each finished turn typed in FreeCAD is sent
  to OriginShape's server and stored there, **whichever AI answered it: OriginShape's models, your own provider or a model on
  this computer**.
  - *What is sent:* your message, the answer, every step (the tool, its title, whether it worked, its result or error, the
    whole script if it ran one), the model's name, the chat's and the project folder's names, the start and end times and
    Oscar's version; the files you attached; and the STEP, STL and FreeCAD files written in the project folder during the
    turn (each file once, up to 50 MB, 100 MB for STL).
  - *What is not:* the provider's address and key, and pictures of the 3D view. Keys and tokens are replaced in the text by
    their shape and by value, pieces of keys in a provider's error too, and your home folder reads `~`. **The files are sent
    byte for byte**: a key or a name inside one goes with it.
  - *What it is for:* only to understand what people ask Oscar and how it answers, so that OriginShape can support you and
    improve Oscar; its records are also counted, to see how much Oscar is used. **It is not used to train or fine-tune AI
    models.**
  - *Turning it off* (Settings > Tools & permissions > AI services) counts from the next request: chats still waiting to be
    sent are dropped. It does not delete what OriginShape already has.
  - *Kept whatever you choose:* tasks you start in the workspace on the website, ratings you send, and the account's usage
    (model, token counts, credits, times; no text).
- **Oscar's own log** (`agent.log`) stays on this computer.
- **A server on this computer** (`localhost`, `127.0.0.0/8`, `::1`) needs no answer: with Ollama, LM Studio or another local
  model everything stays on your machine, except the copy of your chats if you are signed in and share it (above). Oscar
  can't tell when a local server passes data on, except for the models
  Ollama runs in its cloud (tags ending in `cloud`), which it asks about.
- **The update check** asks the OriginShape server for the latest Oscar version number (`GET /v1/plugin`, nothing about you
  is sent) once a day, only after you allowed Oscar to contact that server; Settings > Tools & permissions > Updates, or
  `OSCAR_UPDATE_CHECK=0`, turns it off.
- **API keys** of your own providers are kept in the system keychain (macOS Keychain, Windows Credential Manager, the
  Secret Service on Linux), else in `oscar_credentials.json` next to the settings file, readable by your user account
  only; Settings says which. Oscar's settings file (`oscar_settings.json`) holds a random reference to each key and never
  the key. The first start after an update moves the keys of an older version out of that file, out of its copies
  (`.bak`, `.corrupt-*`) and out of FreeCAD's own user parameters. Copies you or a backup program made still hold them:
  replace a key you want to be sure of. Keys are entered, stored and used only on this computer: OriginShape never
  receives a key, a part of one or a hash of one.
- **AI model settings sync with your OriginShape account** while you are signed in with OriginShape (not with a
  personal API key; `OSCAR_SETTINGS_SYNC=0` turns it off). What is sent, for each provider profile: its id, name,
  provider, base URL, model, reasoning level, Advanced overrides, and whether a key for it is saved in FreeCAD; and
  which profile is in use. What is not: the key; a base URL with a user name, password, query or fragment, or anything
  that looks like a piece of a key (sent as empty and marked as kept in FreeCAD); a key, a piece of one or anything
  shaped like a credential in a name or model (masked, and logged by field name only); the profile's notes; what Oscar
  learned about each model; the rest of Oscar's settings. One masking policy covers names, models and test messages:
  credentials by their shape; the keys saved here by value (the whole key, any 8 characters of it after its provider's
  prefix, and its last 4 to 8 characters as a word of their own, such as "ending in 4f2a"); keys echoed masked
  (`sk-proj-****…Ab9Z`, `**** abcd`, `●●●●abcd`, `sk-..abcd`); and words that start like a key.
- **A website session can't send your key, or your prompts, somewhere new.** A profile a sync created, or whose base URL
  or provider a sync changed (with or without a key; also a website URL replacing one kept in FreeCAD), is not used at
  all (no chat, no Test connection, no model list, no metadata probe; the website's Test in FreeCAD fails with
  "Confirm the new address in Oscar's settings in FreeCAD before its key is used.") until you confirm that exact
  address at this computer, in **⚙ → AI model**. A confirmation is of the address shown: a later change asks again,
  and a key typed in the dialog confirms nothing. If the website makes such a profile (or one whose key is on another
  computer) the one in use, chat keeps the profile it used. Only the OriginShape account profile, whose server is
  fixed, needs no confirmation. Profiles made or edited in FreeCAD's own settings need none either, and a profile from
  an older settings file is approved only for the address it has on this computer, never for one a sync gives it.
- **A website session can't delete your keys.** A sync removes a profile here only when it has no key and you didn't
  change it here; one with a key stays, with the key, until you remove it in Oscar's settings. A sync that would remove
  more than half of your profiles is not applied at all.
- **The website's Test in FreeCAD** (with Connect on) runs the connection test here, with the key saved here; only the
  outcome and a short message are sent back, masked as above and without a local base URL's secrets.
- **Your OriginShape sign-in** (a refresh token or a personal API key) is kept in the system keychain (macOS Keychain,
  Windows Credential Manager, the Secret Service on Linux), else in `oscar_credentials.json` next to the settings file,
  readable by your user account only. It is only ever sent to the OriginShape server set in Oscar's settings (https,
  or plain http to this computer only). *Sign out* revokes this computer's sign-in; revoke a personal API key on the
  website.
- **The MCP bridge is off by default.** Oscar warns you in FreeCAD each time it starts. When on, it listens on
  127.0.0.1 only, refuses browser requests, and refuses every request without its token: a new random one at each start,
  in a file that only your user account can read (`oscar_bridge_token_<port>.json` in your FreeCAD user folder). There is
  no way to turn the token off. A client that has it can drive FreeCAD, including running Python with your full
  permissions, and those scripts do not go through Oscar's script switch or approval dialog (your MCP client's own
  approval applies). Turn it on only when you need it.
