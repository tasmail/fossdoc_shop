# fossdoc_shop

Frappe app of the FossDoc shop (fossdoc.com): the calculation e-mail, the commercial offer PDF and orders.

Developed in the Docker dev bench of `tasmail/erpnext-infra` (`dev-bench/run.sh`), which mounts this directory.
Changes only by pull requests with tests (`dev-bench/run.sh test fossdoc_shop`).

The unit tests need a Frappe site: they run in the dev bench, and CI runs them on a fresh bench of Frappe 15 and of
Frappe 16 (the app is one code line for both; production runs 15). CI also checks the style (`ruff`).

## The order page

`templates/pages/order.html` is a copy of the page of Webshop (`webshop/webshop/templates/pages/order.html`, branch
`version-15`, commit `a355cda`; the file is the same in `version-16`) with one change, the Pay button. The stock page shows `Pay <grand_total>` on every
Sales Order, paid or not; here `templates/pages/order.py` adds the unpaid remainder (the amount that the Payment Request
charges) and the button is shown only for a submitted document with a remainder above zero, printing that remainder.
A paid Sales Order shows a "Paid" mark instead; a Quotation, which cannot be paid, has no button. The page is found
before the one of Webshop because the app is installed after Webshop (`required_apps`); on a Webshop upgrade diff the copy
with the stock file.

## A payment that is already in progress

When the customer presses Pay a second time, ERPNext (`make_payment_request`, order type Shopping Cart) cancels the open
Payment Request of the document and makes a new one. A customer who then pays on the first page of the gateway has paid
for a cancelled request. The shop therefore never replaces a payment in progress (`payment_state.py`, used by the wrapper
`overrides.make_payment_request` and by the order page). The wrapper covers a Sales Order and a Sales Invoice (the rule of
the portal pages and the run as Administrator apply to both); the page asks for the same gateway account and amount.

- **An open request** (docstatus 1, status `Requested` or `Initiated`) of the same gateway account whose amount equals the remaining
  amount is continued, not replaced: Pay (and "Продовжити оплату" in the notice) redirects to the same WayForPay page, the
  same reference (`/wayforpay_checkout?order=<Integration Request>`). The Integration Request is created when the payment
  page is rendered, so a customer who closed the bank page can always go on. When the request was started in the last 15
  minutes the notice also says "if you have already paid, wait for the letter, do not pay again"; the timer only chooses
  the text. A page older than the gateway order life is not reused (a new payment page of the same request is made).
- **The bank answered "in process"** (the Queued Integration Request has a `transactionStatus` in its output, as for the
  anti-fraud checks) and the gateway order has not expired: a hard block. Pay starts nothing, redirects to the page of the
  document (`?payment=processing`, a pop-up shown once and then removed from the address) and the notice has no button.
  The life of the order is the longest `order_timeout` of the WayForPay Settings (a day when not set), like `checkout.py`
  of the wayforpay app.
- A recent open request that does not fit (another amount or account) is never cancelled either: it blocks like the
  answer of the bank. An old one that does not fit goes to ERPNext as before.
- A call with loyalty points while a payment is open is refused with a message and not passed on (the amount would
  differ and ERPNext would cancel the open request).
- Only the order type Shopping Cart is redirected: `cancel_old_payment_requests` of ERPNext runs only in that branch;
  the other order types subtract the open amount and cancel nothing.
- Two presses at once are serialised by a lock of the database connection on the document (`GET_LOCK` of MariaDB, keyed
  by site, doctype and name; `payment_state.document_lock`). A row lock (`FOR UPDATE`) is not enough: it waits for the
  first press, but the reads that follow still see the snapshot that the transaction opened earlier (REPEATABLE READ)
  and miss the request that the first press committed. So after getting the lock the wrapper ends its transaction
  (nothing has been written), looks at the open requests, calls ERPNext or redirects, commits and only then releases the
  lock (in a `finally`, on every path). A press that cannot get the lock in 30 seconds is sent to the page of the document
  with the "in process" notice, not to an error. The order of these calls is asserted in `tests/test_overrides.py`.
- The links disable themselves on the first click (`aria-disabled`, a repeated click or Enter is ignored) and come back
  when the page is restored by the Back button (`pageshow` with `persisted`), see `templates/payment_links.html`.
- The refusal of a call with loyalty points names the open payment and asks to finish it first; it does not promise the
  same page, because that call changes the amount.
- **Unverified: the same reference opened again.** "Continue" opens the page of the same Integration Request, i.e. the
  same `orderReference`, but `payment_form` of the wayforpay app signs a new `orderDate` (the current time) on every
  render. The Purchase page of WayForPay (wiki.wayforpay.com, checked) defines `orderReference` as "unique number of the
  order in merchant's system", `orderDate` as "date of order placing" and `orderTimeout` as "the interval within which the
  order can be paid, in seconds"; it says nothing about a repeated `orderReference`, about a changed `orderDate`, or about
  what `orderTimeout` counts from. So it is not known whether the gateway accepts the second render, and whether the
  timeout runs from the first date. Check it on the test merchant (open the continue link after the first page) before
  relying on it. If it is rejected, the minimal change belongs to the wayforpay app and is not made here: store the first
  `orderDate` in the data of the Integration Request when the form is first built and sign that value again in
  `checkout.payment_form` (and send `orderTimeout` as the time left); the shop code does not change.
- After payment the page shows "Paid".

The texts are Ukrainian source strings translated by `translations/en.csv` and `translations/ru.csv`. The decision
(`payment_state.classify`) is plain Python and tested without a site (`tests/test_payment_state.py`,
`tests/test_order_page.py`); the wrapper (lock, invoices, loyalty points), the translations and the database queries are
tested in the bench (`tests/test_overrides.py`, `tests/test_i18n.py`). The booking of a payment that still arrives for a
cancelled request is the job of the `wayforpay` app.

## Hosting: the reservation of a server address

`hosting/` holds the first step of the hosted rental (plan `docs/fossdoc.com/saas-rental-plan.md` of `tasmail/erpnext-infra`, M1).
It is switched off: `Hosting Settings.enabled` is off by default and nothing changes for the customers until a manager turns it on
(the same page holds the reservation time, 30 minutes, and the limit of 2 reservations per account).

- `hosting/validate.py` is the pure validator of the tenant name (the first label of `<name>.fossdoc.com`), of the organisation name
  and of the administrator e-mail, with the rules of the hosting document. It is tested on every line of the host's own vector
  files: `hosting/vectors/host-domain-vectors.txt` (`[names]`) and `host-init-vectors.txt` (`[subdomain]`, `[org_name]`, `[email]`),
  copies of `prod/domain-vectors.txt` and `prod/init-vectors.txt` of `tasmail/fossdoc-infra` under a first line
  `# source: tasmail/fossdoc-infra@<sha>`, each with its sha256 in a `.sha256` file; the tests fail when a copy no longer matches its
  pin or when the validator differs from a line (the verdict or the number of the first rule). To take a newer host vector copy it
  again under a new source line, update the pin and fix the validator in the same pull request.
  `shop-domain-vectors.txt` is the shop's own supplement (cases the host file lacks); it is not the source of truth. The org name is
  checked as typed by `org_name_rule` (the order of the host); the shop's normalisation (typographic apostrophes and quotes, NFC) is
  applied before it, and the host does not use `org_name` at all (the department is named after the licence owner).
- `Hosted Domain` is one row per name (the name of the record is the subdomain, so the database key decides a race), with no change
  history (it holds the administrator e-mail) and no permission for a customer or a guest.
- `hosting/reservation.py` is the claim, the renewal and the lazy take-over of an expired reservation, as plain Python over a store
  (`hosting/store.py` is the Frappe one). `hosting/api.py` whitelists two methods only: `enabled` (open to a guest, one boolean) and
  `save_cart_fields` (a logged-in customer; the e-mail of the administrator is the one of the session).

- M2, `hosting/cart.py`: the same four custom fields on the Quotation and the Sales Order (`hosting_subdomain`, `hosting_org_name`,
  `hosting_admin_email`, `hosting_state`; not `no_copy`, so the standard mapper copies them when Webshop makes the order; no hook
  copies them). `save_cart_fields` keeps the validated values on the open cart of the customer; the e-mail is the one of the
  session user, the request cannot carry one. The check on the Sales Order (`before_validate`) runs only for a placed order of the
  cart (order type "Shopping Cart") that holds the rental item `FD-RENT-SEAT`, while `Hosting Settings.enabled` is on: a manual
  order, an old order or an order of other items is never touched. It needs a valid name that is still reserved for the account of
  the cart (an expired reservation stays valid until somebody takes the name over), a valid organisation name and the e-mail that
  was frozen with the reservation. Webshop places the order inside `system_permissions()`, where the session user is the
  Administrator, so the account is the `contact_email` of the order (the cart's user). Once a Payment Request of an order exists
  the hosting fields of the order do not change. The payment letter of an order with a server tells that the server is being
  prepared, gives no licence text and carries no licence file (it goes to the server); a letter made before this change is
  replaced once by the migration.

- M4, the hand-over of a paid server (`hosting/handover.py`, `state.py`, `package.py`, `transport.py`, `namecheck.py`, `desk.py`,
  `status.py`):
  - `PaymentRequest.set_as_paid` calls the hook last (after the licence and the letter, with the payment moment in UTC). The hook moves the
    order `'' -> paid` once (a second payment only adds a comment), takes the name (`reserved -> ordered`; a name taken by another account
    or order is `name_lost`) and enqueues `handover` after the commit. It never runs a transport and never commits.
  - `handover` and the retry job (every 5 minutes) start with one compare-and-set (`paid -> handing_over` with a lease; a lease that ran
    out is taken with the attempt number one higher). `done` is terminal; every other result holds only for the current attempt, so a
    late `failed` never overwrites `done`. All writes of `hosting_state` and the other control fields are database updates, and a saved
    stale document gets the stored values of the control fields back.
  - The package: the licence file under `l-<name>-<12 hex of sha256>.xml`, `<name>.fossdoc.com.json` with the frozen administrator
    e-mail only (the host names the department after the `LicenseOwner` of the licence), the values of the host's workflow (`action`,
    `domain`, `licence_file`, `order_ref`; names and words only; the shop has no version, tag or image field: the hosting decides it). The Manual transport (default) leaves the start to the
    owner: the desk page "Hosting hand-over" (System Manager only) lists the orders by state, shows the package, the commands and the
    file-mode note, and has the marks started, done, refused, failed. The name becomes a tombstone when the package is made ready; the
    owner's mark "refused" blocks it. `Hosting Settings.transport = automatic` has no implementation yet: the order is handled as Manual and
    flagged.
  - The shop sends no "server is ready" mail: the HOST mails the buyer when the tenant is finished (the owner marks `done` only after
    the run summary shows `welcome=sent`; `welcome=failed` is repaired by the same deploy again). The payment letter says that FossDoc will
    write when the server is ready.
  - The name step refuses a name of `Hosting Settings.reserved_names` (default `forum`, `site-qa`; the names of the hosting are always
    refused) and a name that answers in DNS (`namecheck.py`; the hosts have no wildcard record). A DNS lookup that fails keeps the
    name and marks it (`Hosted Domain.dns_check = unknown`): the desk flags the order for the owner.
  - The licence generator adds `<Localization>uk-UA</Localization>` to `Info` before it signs, if it is missing (the host cannot fix the
    language after the tenant is created).
  - M5a, the automatic transport (`hosting/automatic.py`, `github.py`; off by default: `Hosting Settings.automatic_transport`): the paid
    order (domain, the licence made at payment, the buyer's e-mail) is encrypted with age (`pyrage`) to the public key of the host and
    sent as the one input `order` of the workflow `deploy-tenant`; nothing is copied by hand. A job (every minute) follows the run: a good
    end is the order `done` (the host mails the buyer) and the run is deleted (five tries in 24 hours); a bad end or no end in 30 minutes
    marks the order for the owner, keeps the run, sends one note to `failure_mail` (no secret, the buyer's address masked) and the Desk
    page gets the button "Повторити". The token is the password field `hosting_token` (read with `get_password`, never logged). Without
    the token and a good key the manual way is used and the owner is told.
  - M5b/M6, several servers and the monthly payment (`hosting/servers.py`, `plan.py`, `topup_mail.py`, the page `/my-servers`): a customer
    may own any number of servers (each paid rental order of a new name is one; the account is the e-mail of the order). **One payment
    pays for ONE MONTH** at the price of a seat per month (`Hosting Settings.rental_months`, default 1, is the paid period). Every payment
    issues a NEW licence file. A server has two dates: `paid_until` ("Оплачено до", the only date the customer sees) and the end of the
    licence = `paid_until` + `licence_buffer_months` (default 1, 0..12; never shown), so a late payment never stops the server. Three
    kinds of order (`hosting/plan.py`; a minimum of two seats for a new server and for the total of a server):
    - `new` (a new server): paid_until = payment + the period; the line is the seats.
    - `renew` ("Продовжити на місяць", `hosting_action = update-licence`, `hosting_kind = renew`): the line is ALL the current seats; the new
      paid_until is the OLD paid_until + one period, whatever the day of the payment; when that end (with the buffer) is already past
      the payment (the server was unpaid for long) the period is counted from the payment day instead (`Plan.fallback`).
    - `seats` ("Додати місця", `hosting_kind = seats`): the line is the ADDED seats for one full period (no proration); paid_until and
      the end of the licence do not change; the licence has the seats of the server plus the added ones. The next renewal charges all.
    The plan is computed when the licence is made and kept on the order (`hosting_seats_after`, `hosting_paid_until`,
    `hosting_anchor_day`), and the server gets its seats and dates only after the run succeeded. **The orders of one server are a chain:**
    the plan of an order starts from the plan that the latest earlier PAID order of the server kept (the row of the server only when there
    is none), under the lock of the server row (Hosted Domain, by its primary key only: no other row is locked), with a LOCKING read of it (a plain read would see the snapshot that the transaction opened before the other payment committed); the TAIL of the chain (the last planned order and what it leaves: `plan_order`, `plan_seats`, `plan_paid_until`, `plan_anchor_day`, `plan_paid_at`) is kept in that row, apart from the applied state (`seats`, `paid_until`, `valid_until`) that a finished run writes; the lock order is one everywhere: a Sales Order row first, then the Hosted Domain row, never a Sales Order lock while the server row is held (checked by a test of the statements and by a payment and a run that overlap). So two orders that were made before either was paid add up (two renewals are two months,
    seats added twice are 5+3 then +2 = 10) and none overwrites the other; the chain follows the order in which the plans are made (a payment that gets the lock after one with a later moment takes the moment one second after it, so the host runs, in the order of the moment, agree with the plans), and an order that has no plan is not planned again after a later one was; a renewal that no longer pays for all the seats of the server by
    then, or added seats that would get a licence that has ended, get no licence and are marked for the owner (`unknown`, a mail).
    A payment in the middle of a chain is never given up: the owner refuses from the END of the chain (a refusal of an earlier payment while a later one was planned on it is rejected with a plain message), and a refusal of the HOST in the middle holds the payment like a failed one (the later ones wait, their note says so, and none runs with seats and dates that count it) until the owner sends it again. The chain of a server that had a planned, unfinished order before the tail existed starts from that order (patch). The host runs of one server are served in the paid order, never two at once: a later order waits in `paid` (no attempt spent) until the
    earlier one is done, is woken when it ends, and when the earlier one waits for the owner (failed, unknown) the later one says so in its
    note (`waits_for_earlier`, flagged on the Desk page); a second payment is not even started while a paid one of the server is not
    finished. **Added seats are not sold** while the licence of the server has ended or ends within two days ("Спочатку продовжіть оплату");
    a renewal always is. A server has at most 1000 seats. **The day does not drift:** the first paid day is the anchor (`hosting_anchor_day`,
    `Hosted Domain.anchor_day`) and every end is that day of its month or the last day of a shorter month (31 Jan, 28 Feb, 31 Mar,
    30 Apr...); the buffer is added the same way. **Days are the days of the site time zone:** the dates are stored in UTC, and the anchor
    and everything the customer reads (`paid_until` of the list and of the history, the date of an order, the texts) are the wall clock of
    the site, so a payment at 00:30 of the site on the 1st is the 1st. The history of a server is its orders (`hosting_subdomain`), shown on the page with the
    kind, the date, the seats, the sum and the paid end after each. One new payment of a server is on its way at a time (`Hosted Domain.topup_order`).
    The licence goes through the same transport with the action `update-licence` and no e-mail; the host sends the buyer nothing, so after the run
    succeeded the shop sends one short mail "Ліцензію оновлено". A licence that was sent is never sent again. The description sent to the
    gateway (the subject of the Payment Request) and the payment mail say what was paid: "FossDoc: сервер <name>.fossdoc.com, N місць, 1 міс."
    ("..., продовження на місяць", "..., додаткові місця: N"). Servers made before keep the date of their licence (`valid_until`); their paid
    end is that date less the buffer (patch `monthly_payment_model`).
  - The front-end contract of the price and cart pages (the front end is not in this app):
    - `fossdoc_shop.hosting.api.my_servers` (GET, logged-in) answers `{"enabled": bool, "servers": [{"subdomain", "address", "seats",
      "paid_until", "state", "can_change", "can_add_seats", "price", "currency", "renew_amount", "orders": [{"order", "kind", "date", "seats", "amount",
      "currency", "paid_until"}]}]}`; `state` is one of `active`, `suspended`, `removed`, `creating`, `updating`; `kind` is `new`, `renew` or
      `seats`; `seats` of an order is the seats of the server after it. `can_change` is False while the server is being made, removed or has a
      payment on its way; `can_add_seats` is False too while the licence of the server has ended or ends within two days (renew first).
      The dates are in the time zone of the site. The end of the licence is never in the answer.
    - New server: the name and firm step as before, `save_cart_fields` (it also sets `hosting_action = deploy` and an empty kind on the
      cart); the cart must have at least two seats (the answer says so in plain words).
    - Existing server: `save_cart_topup(subdomain, kind, seats, lang)` with `kind` `renew` or `seats` (`seats` = the number of ADDED
      seats, only for `seats`). **The front end computes no quantity.** The answer is `{"subdomain", "kind", "line": {"item_code", "qty"},
      "price", "currency", "amount", "cart": bool}`: `line` is the one rental line the cart must hold (renew: all the current seats;
      seats: the added ones); `cart: true` means the cart already holds exactly it and is now the order of that server (name, firm,
      kind, e-mail); `cart: false` means the front end must put that line into the cart (an existing rental line of another quantity is set
      to `line.qty`, the Webshop call `update_cart(item_code, qty)` does it) and call the method again. A cart with any other line, a
      second payment while one is on its way, a server of another account, a removed or being-made server are refused with a plain message.
      The page "Мої сервери" does exactly this (`?server=new` sends the customer to the calculator for one more server).
    - The last call of `save_cart_fields` or `save_cart_topup` wins: the order that is made from the cart is what the cart holds, so a front end
      that lets the customer switch between "new" and "existing" must call the matching method at every switch.
  - Entry points to "Мої сервери" (`/my-servers`): (1) the item "Мої сервери" in the menu of the customer portal, the left menu of
    every portal page. `setup.ensure_portal_menu` (install and every migration) adds it to the table `menu` of Portal Settings once
    (route `/my-servers`, role `Customer`, so a guest and a user who is not a customer do not get it; an item with that route, standard
    or custom, is never added again or changed, so what the managers did with it stays). It is enabled only while `Hosting Settings.enabled`
    is on: saving the switch turns the item on or off (`HostingSettings.on_update`); a row that the managers removed is not made again by
    the switch. (2) The page uses the same portal menu (`show_sidebar`). (3) The status block of the order page of a server links to it.
    The link "Кабінет" in the header and the links in the price and cart pages belong to the site: the page address is `/my-servers`; the
    cart links use `fossdoc_shop.hosting.api.my_servers` and `save_cart_fields` / `save_cart_topup` as described above.
  - Customer words on the order page of a rented server: the status badge is plain ("Очікує оплати", "Оплачено, сервер створюється",
    "Оплачено, ліцензія оновлюється", "Сервер працює", "Потрібна увага"), not "To Deliver and Bill"; an item of the shop (`FD-*`) shows
    its name (the name of the item, or the first line of its description when the name is the code), not the code; the breadcrumbs
    are translated; the licence lines hold the users and, for a rental, "Діє до", and no version of the server. Orders that are not
    a rented server keep the stock page.
  - Starting the payment straight after the order is placed (for the cart script): open, as a page navigation (not an XHR),
    `/api/method/erpnext.accounts.doctype.payment_request.payment_request.make_payment_request?dn=<SAL-ORD-...>&dt=Sales%20Order&submit_doc=1&order_type=Shopping%20Cart`
    while logged in as the customer. It is the same call as the Pay button; `fossdoc_shop.overrides.make_payment_request` answers with
    a redirect to the payment page of the gateway (and, when a payment is already in progress, to the page of the order). The order name
    comes from the place-order call of Webshop (`webshop.webshop.shopping_cart.cart.place_order`).
  - The order page shows the address, the state in the customer's words and the end of the licence; a lost or refused name gets a form
    (`hosting.api.choose_name`).

The rules and the races are tested without a site (`tests/test_hosting_validate.py`, `tests/test_hosting_reservation.py`); the
DocTypes, the lock, the methods and the cart are tested in the bench (`tests/test_hosting_site.py`, `tests/test_hosting_cart.py`,
which makes the company and the item groups with ERPNext's own `before_tests` on a bare site).

## Customers stay off the Desk with Wiki 3

Wiki 3 gives its role `Wiki User` to every user: the patch of the migration from Wiki 2
(`assign_wiki_user_to_active_users`) to every enabled one, Guest included, and its `after_insert` hook to every new one.
Frappe makes that role with desk access and sets the type of a user from the roles at every save, so the customers of the
shop and Guest would become System Users. `wiki_role.keep_off_desk` runs before every migration (`before_migrate`, so
before that patch) and keeps the role without desk access: the type of every user follows the other roles, as before
Wiki 3. The staff keeps the Desk through its own roles; a user whose only role is `Wiki User` is a Website User. A bench
with Wiki 2 (Frappe 15) or without Wiki is left alone.

## Licence

Copyright (c) 2026 Andrii Tkachenko and Andrew Salko. Licensed under the GNU AGPL-3.0-or-later; versions released before this change remain available under the MIT licence they were published with. See `LICENSE`.
