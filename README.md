# shop-schedule

Keeps the Shop Production Board (a claude.ai artifact with a shared database)
in step with ShopMonkey. Each run reads ShopMonkey with GET requests only and
works out which board documents to add, update or remove.

## Pieces

| File | What it does |
|---|---|
| `shop_sync/shopmonkey.py` | Read-only ShopMonkey v3 client: GET only, paced under the 100 requests/minute limit, refuses partial lists |
| `shop_sync/fetch.py` | Pulls statuses, users, open orders, appointments, labor lines, vehicles and customers into one snapshot |
| `shop_sync/sync.py` | Maps the snapshot onto board documents and plans the writes (pure functions, fully tested) |
| `shop_sync/config.json` | Time zone, which ShopMonkey statuses count as in the shop or upcoming, tech names, limits |
| `board/index.html` | Source of the board page (published to the artifact; keep the two in step). Display only: the job queue by default, the ready board at `#ready`, the 5-day schedule at `#schedule`, the lobby board at `#lobby` |
| `tests/` | Unit tests on made-up data: `python3 -m unittest discover -s tests -t .` |

## Where the key comes from

The ShopMonkey API key is a network secret on the **ShopMonkey** cloud
environment. The proxy adds it to requests to `api.shopmonkey.cloud`. It is
never in this repo, in environment variables, or in chat.

## What the sync owns

Board documents written by the sync have `source: "shopmonkey"` and ids
`sm-o-<orderId>` (cars in the shop) or `sm-a-<appointmentId>` (upcoming work).

- **From ShopMonkey (overwritten each run):** RO, vehicle, customer, stage
  (ShopMonkey status), stage date, due date, techs, hours left per tech split
  into authorized / not authorized, hours of labor done (`smHoursDone`), `tags` ([{name, color}] from the
  order's labels), `advisor` (service writer, e.g. "Kim S."), parts counts
  (`partsTotal`, `partsIn`, `partsWaiting` from the part lines' status fields),
  per-service approval and parts (`services` [{name, auth, partsTotal, partsIn,
  hours, hoursLeft}], `servicesAuth`, and `authPartsTotal` / `authPartsIn` /
  `authPartsWaiting` counting parts on authorized services only), and
  `apptStart`, when the car was booked to arrive (its latest appointment), so
  the lobby board can list today's drop-offs after they arrive.
- **Work-done statuses:** an order in one of `work_done_statuses`
  (Completed / File Review, Ready For Pickup) counts every labor line as done,
  ticked or not, so a finished car frees its tech's time.
- **Board only (never written by the sync):** `spot`, `note`, `schedOrder`,
  `hoursLeft` (a manual override of ShopMonkey's hours). The board page no
  longer edits these, but still honors `schedOrder` and `hoursLeft` if set.
  Techs on ShopMonkey jobs are only assigned in ShopMonkey.
- **Each run** also sets `config/sync` (`lastRun`, counts); the board header shows it and turns red after 3 hours.
- **Hours done today:** `config/done` holds each tech's labor hours finished
  today. ShopMonkey has no reliable completion time on a labor line, so the
  sync notices lines that became done since its last run (`known` lists the
  done lines it has seen). The tally starts over each Pacific day and isn't
  capped, so a tech who beats book time shows hours over their limit.
- **Removed:** cars whose order is archived or leaves the in-shop statuses;
  appointments that have arrived, passed or been cancelled; pencilled jobs
  that match a ShopMonkey appointment (same customer, same Pacific day);
  sample rows, once live data exists.

## Running a sync (what the scheduled session does)

`RUN` is a fresh scratch directory. Snapshots contain customer data: keep them
out of the repo (`runs/` is git-ignored).

1. `python3 -m shop_sync fetch --out RUN/sm.json`
2. Save the board with the artifact-database tool (`list` with `out_dir` = `RUN/board`)
   for `vehicles`, `appointments` and `config` (holds `shop`, `sync` and `done`). Write
   `RUN/board/versions.json` mapping `"<collection>/<doc_id>"` to the
   `version` each listing reported.
3. `python3 -m shop_sync plan --sm RUN/sm.json --board RUN/board --out RUN/plan`
4. Apply each `RUN/plan/batch-NN.json` with one artifact-database `batch` call
   (the entries already carry `if_version` and `file_path`). If a batch is
   refused because a document changed, start again from step 2.

If step 1 fails for any reason, stop: never plan from a partial snapshot.

## The boards

The page is display only: nothing on it can be clicked or edited, on a TV, a
tech's laptop or a phone. It keeps the screen awake and redraws as the sync
writes.

- **Job queue** (default): what can be worked next, instead of who it's
  assigned to. Three columns:
  - *Ready to work*, numbered, #1 marked NEXT UP: Diagnosis, In Progress with
    no tech on it, and Parts Hold jobs whose parts are all received (or tagged "Parts here"). Order: a `Next`
    tag, then severity, then due date, then longest waiting.
  - *Being worked*: each active tech and their In Progress jobs ("Free" when
    none), then bookings coming in today and the next workday.
  - *Waiting*: Parts Hold (or tagged "Parts ordered"), Service Advisor Review,
    sublet (Kniesels). Completed / Ready For Pickup leave the queue.
  Color: the card's left edge is its state, a dot is the tech, chips are the
  ShopMonkey tags in their colors, a badge is the service advisor's initials,
  and a red/orange dot is severity from tags (Urgent, Rush, Comeback, Safety =
  red; Tow-In, Waiter = orange). The rules are constants at the top of the
  queue section in `board/index.html`.
- **Ready board** (`#ready`): buckets from approvals, parts and labor instead
  of ShopMonkey statuses. *Needs approval*: no authorized service (and no
  `Authorized` / `Approved` tag). *Waiting on parts*: approved, but parts on
  the authorized services aren't all received (or tagged "Parts ordered"),
  plus cars at sublet. *Ready for repairs*: approved and every part on the
  authorized services is in (or tagged "Parts here", or none needed), no
  labor done yet; ordered like the queue. *In repair*: labor started on it.
  Finished when all authorized labor is done or the order is Completed /
  Ready For Pickup.
- **5-day schedule** (`#schedule`): a rolling 5 workdays, one column per day. Each
  column shows every tech's booked hours against their hours that day (today:
  hours still to go against what's left of the shop day, plus hours done
  today from `config/done`), then the jobs in each tech's color with the
  ShopMonkey status. Dashed cards are bookings not yet in the shop; grey dotted
  cards have no tech. Cars in Parts Hold or Service Advisor Review sit in the
  On hold strip and take no schedule time. On a big screen the type shrinks to
  fit; past 70% each day shows "+N more".
- **Lobby board** (`#lobby`): today's drop-offs (expected, or checked in) and
  pick-ups (ready, or due today), with only the vehicle, its color, a masked
  name and a plain status. No RO numbers, hours, techs, notes or prices. Long
  lists turn pages every 12 seconds.

Settings live in `config/shop` and are changed with the artifact-database tool
(ask Claude), since the board has no settings screen:

| Field | Meaning |
|---|---|
| `open`, `close`, `lunchStart`, `lunchHours` | Shop day |
| `techs[]`: `name`, `active`, `hours` (per weekday 1-5), `color` | Techs on the schedule; `color` (e.g. `"#4f8cff"`) overrides the default palette, which follows list order |
| `diagMinHours` | Least hours a diagnosis job holds (default 2, 0 turns it off) |
| `lobbyNames` | `initial` (default, "S."), `last`, or `none` |
