# Delovye Linii checkout adapter

[Русский](README.ru.md)

This is a free, open-source 1sell module under the [MIT License](LICENSE). Install the exact trusted wheel for the intended shop in a test 1sell installation. The bundled transport is loopback-only and has passed synthetic acceptance. A real provider profile requires separate external acceptance before use. The module creates a draft only. External acceptance of the draft and handover for dispatch remains pending.

Synthetic `checkout-adapter/v1` provider for road freight in Russia. The wheel registers `shipping:dellin@0.1.1` for RUB. The `door` method uses the saved delivery address. The `pickup-point` method uses the carrier terminal configured for that merchant profile. A quote supports multiple boxes in one shipment, two or more separately quoted shipments, fixed minor units, and a delivery estimate. The adapter compares the fresh carrier price and delivery date against the accepted quote before forming a draft. It stops for changed pricing, a later arrival, or a past handover date. [Calculator API](https://dev.dellin.ru/api/calculation/calculator/), [oversize parameters](https://dev.dellin.ru/api/catalogs/parametry-negabaritnogo-gruza/).

The LTL request uses an authorized session, a pinned sender account with address book contact and phone IDs and `inOrder: false`. Core sees the confirmed draft as `pending`. The external order number is carried in `payment.cashOnDelivery[0].orderNumber` without `products` or any amount. The carrier documents this as a reference-only use of the field for authorized requests. Readback requires exactly one journal entry with the matching order number and matching customer UID. The document ID in the immediate response, when present, must match the request document in that entry. Missing or conflicting evidence yields `unknown`. When the first response supplies a request ID, the adapter returns a private `dellin-request:<id>` reference even if confirmation fails. Subsequent lookup only reads the journal and checks that reference again. Core must retain the original operation and its private reference across retries. A Core build that drops references from unknown shipping results can check synthetic success and lost responses, but does not support recovery after conflicting request IDs. Tracking is present only after the journal supplies a confirmed waybill document. [LTL requests](https://dev.dellin.ru/api/ordering/ltl-request/), [order journal](https://dev.dellin.ru/api/orders/search/), [status directory](https://dev.dellin.ru/api/catalogs/directories/).

## Run the synthetic tests

Use Python 3.11 with setuptools 79.0.1, Git, pip and Linux network namespaces. The replay script builds and verifies the wheel from the current commit, installs it in a temporary directory, and enables only loopback for the tests.

```sh
./tools/replay.sh /absolute/path/to/wheels
```

For Core integration on a disposable stand, pin `CHECKOUT_ADAPTERS_V1_INSTALLED=shipping:dellin@0.1.1`, set `ONESELL_DELLIN_REHEARSAL=1`, and run the synthetic authority in the same isolated network namespace.

```sh
python3 -I tools/serve.py --db /absolute/disposable/dellin.sqlite
```

The test profile uses `mode: test`, synthetic `app-key` and `session-id`, plus operator settings for customer UID, sender counteragent, address book contact and phone IDs, origin and arrival terminals and cities, freight code and volumetric divisor. Use the profiles in [the integration tests](tests/test_adapter.py). The wheel always connects to `127.0.0.1:8417`. The simulator stores drafts and faults in its own SQLite database, so restart tests can check the same operation across process lifetimes.

## Release boundary

This version has completed synthetic tests only. It fixes a next-day handover policy for the fixture and has no live account, departure calendar, booking, label, cancellation, or cargo insurance flow. A carrier pilot needs a test account with access to `customerUid`, an agreed route and handover calendar, and observed booking semantics. PDF labels and cancellation require separate verification of their write and recovery behavior. [Marking API](https://dev.dellin.ru/api/marking/labels/).
