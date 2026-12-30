## [Unreleased]
### Added
- **AI model settings synced with your OriginShape account**: signed in with OriginShape, whether you use the account
  or your own provider, your provider profiles (name, provider, base URL, model, reasoning, Advanced overrides)
  and the one in use are the same in FreeCAD and on the website (Settings → AI model). Oscar syncs when the panel
  opens, after you sign in, when you open its settings, after Save (and a profile picked in the panel), and before a
  chat when the last check is more than a minute old, always in the background. Each setting is merged on its own; when
  both sides changed the same one, the website's wins on a fetch and yours on a Save. **API keys never leave this
  computer** (the website only learns whether a key is saved here), nor does a base URL with a user, password, query or
  fragment in it, nor the profiles' notes. A profile made on the website, or whose base URL or provider the website
  changed, is not used (nor its key sent) until you confirm its address in Oscar's settings; a website pick of such a
  profile, or of one whose key is on another computer, doesn't switch chat until then. A profile with a key that the
  website removed stays until you remove or keep it here, and a sync that would remove more than half of your profiles
  is not applied. Keys, and pieces of keys providers echo in errors, are masked in everything sent. A setting
  OriginShape refuses is named in the settings, with the profile. `OSCAR_SETTINGS_SYNC=0` keeps the settings local.
- **Test in FreeCAD**: with Connect on, the website can ask FreeCAD to test a profile; the test runs here with the key
  saved here, on the latest settings, and only its result comes back, scrubbed of the key.
- **A mesh with holes points at the OriginShape workspace's Repair**: when `import_file` can't make a solid of an open
  mesh, the model is told that the user can repair it in the workspace (Repair, then "Use the repaired copy"), as the
  way to go for a task from the workspace and as an option for a chat in FreeCAD. A workspace attachment's
  `repaired_from` (the original's name) is read.
### Changed
- **Oscar uses FreeCAD's recommended addon layout**: the code is in `freecad/Oscar/` and is imported as
  `freecad.Oscar` (it was a top-level `oscar` package), and Oscar no longer changes Python's `sys.path`. An install
  from the Addon Manager needs nothing. A macro of your own that imports `oscar` needs `freecad.Oscar` instead, and so
  does a `rebuild.py` or a reconstruction macro saved by an older Oscar (the next turn in that chat writes a new
  `rebuild.py`).
- **The OriginShape account's models are shown by their own names**: Claude Sonnet 5.5 and Claude Opus 5.5
  (they were Origin1 and Origin1 Super), and Sarvam-105B when your account offers it. Nothing else changes: the
  same models, at the same credits. A Sarvam-105B choice made on the website now stays when Oscar syncs.
- **Every provider profile has a stable id** in `oscar_settings.json`, and the profile in use is remembered by it, so a
  rename never switches profiles. Older settings files get their ids when they are read (nothing is rewritten until
  the next save), and an older Oscar can still read and save the file.

### Security
- **Sharing your chats with OriginShape is now a choice, and covers every AI you use**: since 0.2.1 OriginShape kept a copy
  of each chat on its account, and there was no way to use the account without it. The question Oscar asks before it
  contacts OriginShape now has a box, **Share a copy of my chats with OriginShape**. It starts ticked; nothing is sent until
  you click *Allow*, and without it the account works the same and OriginShape keeps no copy. While it is on and you are
  signed in, the copy now also covers chats with **your own provider or a local model**, which were never sent before: your
  messages, the answers, the steps with their scripts and results, the files you attached and the STEP, STL and FreeCAD
  files Oscar wrote, but never your key or the provider's address. OriginShape uses the copy only to understand what people
  ask Oscar and how it answers, so that it can support you and improve Oscar, and **never to train or fine-tune AI models**.
  Everyone is asked, also if you allowed OriginShape before.
  ⚙ → Tools & permissions → *AI services* changes it at any time, and chats still waiting to be sent are then dropped.
- **SECURITY.md and the README say what OriginShape keeps**: the chats, scripts and files in that copy, that files are sent as
  they are, and what is kept whatever you choose (workspace tasks, ratings, usage).
- **The MCP bridge always needs its token, and warns you first**: every request must carry the token that Oscar writes to
  a file only you can read (`oscar_bridge_token_<port>.json` in the FreeCAD user folder), and
  `OSCAR_BRIDGE_REQUIRE_TOKEN=0`, which switched that off, is gone. Starting the bridge now shows in FreeCAD what a
  connected AI app can do (run code with your full permissions) and starts only if you say so; a bridge set to start
  with FreeCAD shows the warning as a notification and in the Report view.
- **You see every script before it runs**: with *Let Oscar run Python scripts it writes* on, the question now shows the
  whole script at once (it was under *Show Details*, and the question in the chat panel left it out), in a window you
  can enlarge, with characters that can't be seen on screen written out. *Run all scripts this turn* is gone: each script
  is asked about. The workspace offers a script for approval only when it can show all of it, and `OSCAR_ALLOW_CODE=1`
  no longer skips the question while FreeCAD's window is open. The operations of a mesh repair are shown the same way.
- **Your providers' API keys are in the system keychain** (macOS Keychain, Windows Credential Manager, the Secret Service
  on Linux), like your OriginShape sign-in, and no longer in plain text in `oscar_settings.json`. Oscar moves the keys you
  have when it first reads them, out of the settings file's copies and FreeCAD's user parameters too. Where no keychain
  can be used they go to `oscar_credentials.json`, readable by your user account only, and Settings says so. An older
  Oscar doesn't find them: after going back to one, enter the keys again.
- **No AI service is chosen for you**: a new Oscar started on the OriginShape account's profile, and *Add* in the
  settings started from Anthropic. Now nothing is selected: the panel asks which service to use (your own provider, a
  local model or an OriginShape account), a new profile has no provider until you pick one, and a profile without a base
  URL is refused instead of going to OpenAI. The last profile can be removed too. Your existing profiles stay as they are.
- **Oscar asks before it sends anything to an AI service**: the first time it needs a remote service, Oscar names it, lists
  every kind of data it sends there (also what it sends by itself, such as pictures of the 3D view), and sends nothing until
  you click *Allow*. This covers chat, *Test connection*, *Load models*, signing in to OriginShape, the workspace and the
  update check, which used to run once a day without asking. The answer is per service, is asked for again when the service
  or the kinds of data change, and can be taken back in ⚙ → Tools & permissions → *AI services*. Local models need none.
  After this update Oscar asks once for each service you already use.

### Fixed
- **Pictures of the model are taken with the camera at rest**: FreeCAD turns the camera to a standard view in an animation
  of about half a second, and Oscar took its picture during it. The first try was then often blank and the second could
  show the model from an angle on the way there, or be blank too ("no screenshot: blank frame"). The animation is now off
  while Oscar takes a picture, and back afterwards.
- **The source mesh no longer appears as a second model after a rebuild** (#5): when a finished turn
  rebuilds an imported STL/OBJ into a solid body, the mesh it traced over is hidden at the end of the
  turn (the body is the deliverable; the mesh stays in the tree as a reference and the saved model
  carries the hidden state). Only meshes Oscar itself imported are hidden, and only in the document the
  turn built the deliverable in — a scan imported for a fit check or measurement is never touched, a
  capped or unverified build keeps its mesh visible, and a later turn does not hide a mesh the user
  showed again on purpose. Reverting the turn brings the mesh back: the engine's turn snapshot now
  records mesh visibility and the revert restores it.
- **Chats are independent** (#2): a turn writes only to the chat that started it. Its transcript, plan,
  artifacts, project folder, attachments, undelivered images, unfinished composer text and turn record are
  kept per chat, and switching chats (the picker, New chat, Chat search) is allowed while a turn runs — a
  message sent in another chat then waits in that chat instead of steering the running turn.
- A queued message whose send was blocked (signed out, new Terms, no key…) no longer disappears together
  with what the user was typing: it keeps waiting in its chat and the composer is left alone.
- Picking the chat that is already shown no longer wipes the message being typed.
- A message queued in the chat on screen goes out when the panel becomes free, even when other chats
  queued messages before it.
- The pause, stop and Esc controls act on the running turn only while its chat is shown; in another chat
  the send button sends (queuing there), Esc belongs to the application again, and the running turn's
  status line, heartbeat and Act-now button do not show.
- A turn whose first request failed for an account reason gives its message back to its own chat also when
  another chat is on screen: the message returns to that chat's input (it used to stay in its history
  unanswered), and the same now holds for an undelivered steered message.
- A queued message that is still waiting when its chat is opened later asks before it is sent.

## [0.2.1] - 2026-10-28

The first public release: 0.2.0 (released internally) with these fixes.

### Fixed

- **Brackets and fixtures are built from a FeaturePlan again**: `apply_feature_plan` and `reapply_plan_feature` were
  hidden for those requests along with the enclosure kit's tools, so the structured-part playbook never switched on
  and the model fell back to scripts. Enclosures still build with `build_enclosure`.
- **The parameter tools work on FeaturePlan parts**: `set_parameter`, `set_parameters`, `get_parameters` and
  `bind_expression` found only the `Params` sheet, but a part built by `apply_feature_plan` keeps its parameters in
  `Parameters` (0.2.0 said every dimension lives in one `Params` sheet; that holds for enclosures and scripted parts).
  `set_parameters` no longer creates a `Params` sheet beside the plan's that drives nothing, and a name in both sheets
  is changed where the model is bound to it. A value given with a unit ("6 mm") goes into a plan sheet as a plain
  number, as the plan writes it. A sheet of your own named `Parameters` is never edited.
- **A bracket or fixture plan completes its steps**: one `apply_feature_plan` call builds the whole part, so it now
  counts for the holes, fillets and locating steps whose features the plan contains, instead of leaving them to a bare
  "done" the app does not accept. The build steps of these templates suggest the plan first, then scripts.

With the OriginShape account:

- **OriginShape's Terms and Privacy Policy, and a copy of your chats** (missing from these notes when 0.2.1 came out): the
  account asks you to accept both before you chat with it. From then on OriginShape keeps each chat on the account: your
  messages, the answers, the steps and scripts, the files you attached and the STEP, STL and FreeCAD files Oscar wrote.
  Chats with your own provider are not sent.
- **A dropped connection to the model is retried**: the server's "connection to the model was interrupted" (and
  Anthropic's own `api_error`) ended the turn instead of being sent again.
- **Clearer account messages**: a long chat that needs more credits set aside than are left says so ("start a new
  chat") instead of "no credits left"; the daily usage limit says when it resets instead of "rate limited, try again in
  41234 s"; one model that isn't available is named instead of "no AI model configured"; other server errors show
  their message, not raw JSON; a reply the server shortened because credits are low says that instead of blaming the
  model's output budget.
- **Credits as the website shows them**: the balance, with what a running request holds, instead of the available
  credits (FreeCAD could say 0 while the website said 12). A trial account is offered **Choose a plan**, not **Buy
  credits** (credit packs are for subscribers).
- **Two FreeCADs no longer sign each other out**: they shared one stored refresh token and the second sent an
  already-used copy, which the server ends the sign-in for. A renewal now waits for the other FreeCAD and uses the
  token it stored.
- **A browser sign-in waits 10 minutes**, as long as the server keeps the request (it gave up after 5).
- **A suspended account is told so**, instead of "sign in again" (and a browser or code sign-in no longer waits out
  its timeout).
- **A model's output cap and a retired model name** (`oscar-default`, `oscar-fast`) follow the server's model list:
  a retired name got a 32k window, 4096 output tokens and no caching. Only `os_live_` keys are taken as API keys.

In the OriginShape workspace (tasks from the browser):

- **A long download or export no longer costs the turn its answer**: FreeCAD went quiet while it downloaded attachments
  or made previews and exports, and after 2 minutes the server gave the turn to FreeCAD again (built twice, the first
  answer lost). FreeCAD now keeps saying it's there.
- **An export the server was too busy for is sent again**, and the browser is told if one still couldn't be uploaded.
- **Reverting past a prompt FreeCAD refused** no longer fails with "FreeCAD was restarted".
- **Stop closes an approval that is waiting**, instead of after two minutes.

## [0.2.0] - 2026-10-25

An internal release. Everything it added is in the first public release, 0.2.1.

### Added

- **A chat panel inside FreeCAD** that builds parametric parts: every dimension in one `Params` spreadsheet, with
  sketches, pads, pockets, holes and fillets bound to it. The panel shows the plan, one row per step with a snapshot,
  and a summary of what was checked and what was not. Pause, steer, stop, revert a turn or rewind to any step.
- **43 CAD tools**: documents and objects, sketches and features, structured FeaturePlans, enclosures for boards
  (Raspberry Pi, Arduino, ESP32, Jetson Nano), parameters, reference parts, validation and fit checks, FEM, web
  lookup, saving and export (STEP, STL).
- **A project folder per chat**: the model, every step and script, snapshots, notes, exports and a `rebuild.py`.
- **Any AI provider**: an OriginShape account (no API key), or your own key for Anthropic, OpenAI, Google Gemini,
  OpenRouter, Mistral, DeepSeek, Groq, xAI and more, or a local model through Ollama or LM Studio.
- **The OriginShape account**: sign in on [app.originshape.design](https://app.originshape.design) in the browser
  (the tab then shows how the sign-in ended) or with a code, credits in the panel header, and the account's models
  (listed by the server, so new ones work without a new Oscar). Sign-in always goes to app.originshape.design; to test
  against another OriginShape server, turn on Use a custom server in Settings → Account → Developer: server address.
- **The OriginShape workspace**: tasks started at app.originshape.design/studio run in this FreeCAD, with live steps,
  previews, exports, files attached in the browser, approvals answerable in the browser, models sent from the browser
  opened here, and reverts.
- **Updates**: Oscar checks once a day whether a newer version is out (Oscar → Check for Updates… at any time; off in
  Settings). When the server needs a newer Oscar, the account pauses with an "Update Oscar" card while your own
  providers keep working.
- **The pen**: draw on the 3D view to show where to change the model. Rename and search your chats.
- **Safety**: model-written Python scripts off by default and approved one by one; network access asked for; the
  OriginShape sign-in kept in the system keychain; an MCP bridge for other AI apps, off by default.

[Unreleased]: https://github.com/Originshape/Oscar-Freecad/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/Originshape/Oscar-Freecad/releases/tag/v0.2.1
[0.2.0]: https://github.com/Originshape/Oscar-Freecad/releases/tag/v0.2.0
## [Unreleased]
### Added
- **AI model settings synced with your OriginShape account**: signed in with OriginShape, whether you use the account
  or your own provider, your provider profiles (name, provider, base URL, model, reasoning, Advanced overrides)
  and the one in use are the same in FreeCAD and on the website (Settings → AI model). Oscar syncs when the panel
  opens, after you sign in, when you open its settings, after Save (and a profile picked in the panel), and before a
  chat when the last check is more than a minute old, always in the background. Each setting is merged on its own; when
  both sides changed the same one, the website's wins on a fetch and yours on a Save. **API keys never leave this
  computer** (the website only learns whether a key is saved here), nor does a base URL with a user, password, query or
  fragment in it, nor the profiles' notes. A profile made on the website, or whose base URL or provider the website
  changed, is not used (nor its key sent) until you confirm its address in Oscar's settings; a website pick of such a
  profile, or of one whose key is on another computer, doesn't switch chat until then. A profile with a key that the
  website removed stays until you remove or keep it here, and a sync that would remove more than half of your profiles
  is not applied. Keys, and pieces of keys providers echo in errors, are masked in everything sent. A setting
  OriginShape refuses is named in the settings, with the profile. `OSCAR_SETTINGS_SYNC=0` keeps the settings local.
- **Test in FreeCAD**: with Connect on, the website can ask FreeCAD to test a profile; the test runs here with the key
  saved here, on the latest settings, and only its result comes back, scrubbed of the key.
- **A mesh with holes points at the OriginShape workspace's Repair**: when `import_file` can't make a solid of an open
  mesh, the model is told that the user can repair it in the workspace (Repair, then "Use the repaired copy"), as the
  way to go for a task from the workspace and as an option for a chat in FreeCAD. A workspace attachment's
  `repaired_from` (the original's name) is read.
### Changed
- **Every provider profile has a stable id** in `oscar_settings.json`, and the profile in use is remembered by it, so a
  rename never switches profiles. Older settings files get their ids when they are read (nothing is rewritten until
  the next save), and an older Oscar can still read and save the file.

The reconstruction-accuracy stack (Issues 003 + the reconstruction backlog): mesh-to-
parametric-CAD with honest evidence at every stage.
### Added
- Noise-adaptive recognition (K1): sigma from leave-one-out plane residuals; every gate
  derives from the measured noise; scan-quality report (G5) with completeness
  (outer-rim / hole-opening / dropout classification, through-pairing), integrity
  (doubled surfaces via exact raycasts, spikes with isolation guards) and plausibility
  (mm/inch, minimum detectable hole radius) gating the reconstruction outcome.
- Validated repair (K2/G6): copy-based repair with per-operation trial validation; the
  loop-aware fill policy fills only tiny flat pinholes after authorization, records
  `missing_regions`, and never closes a genuine opening.
- Provenance ledger (K3): original/modified/synthetic/removed categories, coordinate-
  keyed and verified; analysis evidence files; the accuracy report `ACCURACY.md` (V-4).
- Units (K4): 3MF source-unit recovery, mm/inch grid evidence, user-confirmed
  conversions on a copy.
- Primitive fitting (G2/G12): sphere/cone/torus LM fitters with nested F-test gates;
  region absorb/merge/upgrade. Fillet/chamfer recognition (G7) feeding measured dress
  ops. Nominal dimension snapping (G8) with the 2-sigma evidence band and drill-size
  suggestions (never forced on hole diameters).
- Routes: prismatic (R-2 section outlines, R-3 blind/counterbore/countersink holes) and
  rotational (R-4: revolution profiles from recognized coaxial cylinders). Datums and
  symmetry proposals (G10) in analysis.
- Validation: exact worst-point deviation and signed missing/excess clusters (V-1);
  export re-import equality verdicts (V-2); the headless rebuild check now produces the
  `rebuild` validation id (V-3).
- The mesh workflow router (W-1), the measured-only deviation mask (G6), benchmark
  corpus and runner (B-1, `scripts/benchmark_recon.py`), plan macro export (S8), and
  the 100k-facet performance tier check (S8).
- CI runs the reconstruction suites on FreeCAD 1.1.3 and 1.1.4 (K5).
### Changed
- The source mesh is hidden at finalize only after a VERIFIED outcome (W-2) and shown
  again when an outcome loses verification; it is never deleted.
- `step_collision` removed from the validation catalog (V-3): its evidence is the
  reference interference rows under `fit.interference`.
### Fixed
- Interactive decisions answered from the question bar actually reach the waiting agent
  (the "answer accepted by the UI, then denied after 120 s" bug): a QuestionsBar click for
  an open netguard question (permission / mesh-repair approval) now settles that question's
  waiting worker through the same path a card click takes, instead of silently becoming a
  queued chat message while the deadline denied the request. Bar answers are routed by
  tracked question ownership, are consumed exactly once, are refused for another chat's
  question, and report "no longer open" when the deadline already closed the request —
  they are never sent into the chat as if accepted. Typed bar answers for choice-only
  questions are refused the same way, and a timed-out decision card shows its real
  timeout instead of the renderer's 120 s default.
- The mesh-intent router is wired into the turn pipeline (W-1): any scan request runs
  the doctrine regardless of phrasing.
- Filleted parts reconstruct reliably: the section loop fitter's smoothing no longer
  drags corners inward (the root cause of the +7 % padded outline) — corner vertices
  keep their raw positions.
- Dome caps reconstruct with measured meridian arcs instead of overfilling staircase
  approximations; cross-holes are drilled as native PartDesign features on rotational
  parts; flat scan dropouts are bypassed without filling under an evidence-aware gate
  (never verified, always masked and reported), while one-sided scans, unseen openings
  and curved dropouts keep honest per-loop refusals.
- The GUI smoke test writes its log as UTF-8 (Windows cp1252 crashed it) and its
  thought-step check matches its name; 69/69 checks pass on the real GUI.

## [0.2.1] - 2026-10-28

The first public release: 0.2.0 (released internally) with these fixes.

### Fixed

- **Brackets and fixtures are built from a FeaturePlan again**: `apply_feature_plan` and `reapply_plan_feature` were
  hidden for those requests along with the enclosure kit's tools, so the structured-part playbook never switched on
  and the model fell back to scripts. Enclosures still build with `build_enclosure`.
- **The parameter tools work on FeaturePlan parts**: `set_parameter`, `set_parameters`, `get_parameters` and
  `bind_expression` found only the `Params` sheet, but a part built by `apply_feature_plan` keeps its parameters in
  `Parameters` (0.2.0 said every dimension lives in one `Params` sheet; that holds for enclosures and scripted parts).
  `set_parameters` no longer creates a `Params` sheet beside the plan's that drives nothing, and a name in both sheets
  is changed where the model is bound to it. A value given with a unit ("6 mm") goes into a plan sheet as a plain
  number, as the plan writes it. A sheet of your own named `Parameters` is never edited.
- **A bracket or fixture plan completes its steps**: one `apply_feature_plan` call builds the whole part, so it now
  counts for the holes, fillets and locating steps whose features the plan contains, instead of leaving them to a bare
  "done" the app does not accept. The build steps of these templates suggest the plan first, then scripts.

With the OriginShape account:

- **A dropped connection to the model is retried**: the server's "connection to the model was interrupted" (and
  Anthropic's own `api_error`) ended the turn instead of being sent again.
- **Clearer account messages**: a long chat that needs more credits set aside than are left says so ("start a new
  chat") instead of "no credits left"; the daily usage limit says when it resets instead of "rate limited, try again in
  41234 s"; one model that isn't available is named instead of "no AI model configured"; other server errors show
  their message, not raw JSON; a reply the server shortened because credits are low says that instead of blaming the
  model's output budget.
- **Credits as the website shows them**: the balance, with what a running request holds, instead of the available
  credits (FreeCAD could say 0 while the website said 12). A trial account is offered **Choose a plan**, not **Buy
  credits** (credit packs are for subscribers).
- **Two FreeCADs no longer sign each other out**: they shared one stored refresh token and the second sent an
  already-used copy, which the server ends the sign-in for. A renewal now waits for the other FreeCAD and uses the
  token it stored.
- **A browser sign-in waits 10 minutes**, as long as the server keeps the request (it gave up after 5).
- **A suspended account is told so**, instead of "sign in again" (and a browser or code sign-in no longer waits out
  its timeout).
- **A model's output cap and a retired model name** (`oscar-default`, `oscar-fast`) follow the server's model list:
  a retired name got a 32k window, 4096 output tokens and no caching. Only `os_live_` keys are taken as API keys.

In the OriginShape workspace (tasks from the browser):

- **A long download or export no longer costs the turn its answer**: FreeCAD went quiet while it downloaded attachments
  or made previews and exports, and after 2 minutes the server gave the turn to FreeCAD again (built twice, the first
  answer lost). FreeCAD now keeps saying it's there.
- **An export the server was too busy for is sent again**, and the browser is told if one still couldn't be uploaded.
- **Reverting past a prompt FreeCAD refused** no longer fails with "FreeCAD was restarted".
- **Stop closes an approval that is waiting**, instead of after two minutes.

## [0.2.0] - 2026-10-25

An internal release. Everything it added is in the first public release, 0.2.1.

### Added

- **A chat panel inside FreeCAD** that builds parametric parts: every dimension in one `Params` spreadsheet, with
  sketches, pads, pockets, holes and fillets bound to it. The panel shows the plan, one row per step with a snapshot,
  and a summary of what was checked and what was not. Pause, steer, stop, revert a turn or rewind to any step.
- **43 CAD tools**: documents and objects, sketches and features, structured FeaturePlans, enclosures for boards
  (Raspberry Pi, Arduino, ESP32, Jetson Nano), parameters, reference parts, validation and fit checks, FEM, web
  lookup, saving and export (STEP, STL).
- **A project folder per chat**: the model, every step and script, snapshots, notes, exports and a `rebuild.py`.
- **Any AI provider**: an OriginShape account (no API key), or your own key for Anthropic, OpenAI, Google Gemini,
  OpenRouter, Mistral, DeepSeek, Groq, xAI and more, or a local model through Ollama or LM Studio.
- **The OriginShape account**: sign in on [app.originshape.design](https://app.originshape.design) in the browser
  (the tab then shows how the sign-in ended) or with a code, credits in the panel header, and the account's models
  (listed by the server, so new ones work without a new Oscar). Sign-in always goes to app.originshape.design; to test
  against another OriginShape server, turn on Use a custom server in Settings → Account → Developer: server address.
- **The OriginShape workspace**: tasks started at app.originshape.design/studio run in this FreeCAD, with live steps,
  previews, exports, files attached in the browser, approvals answerable in the browser, models sent from the browser
  opened here, and reverts.
- **Updates**: Oscar checks once a day whether a newer version is out (Oscar → Check for Updates… at any time; off in
  Settings). When the server needs a newer Oscar, the account pauses with an "Update Oscar" card while your own
  providers keep working.
- **The pen**: draw on the 3D view to show where to change the model. Rename and search your chats.
- **Safety**: model-written Python scripts off by default and approved one by one; network access asked for; the
  OriginShape sign-in kept in the system keychain; an MCP bridge for other AI apps, off by default.

[Unreleased]: https://github.com/Originshape/Oscar-Freecad/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/Originshape/Oscar-Freecad/releases/tag/v0.2.1
[0.2.0]: https://github.com/Originshape/Oscar-Freecad/releases/tag/v0.2.0
