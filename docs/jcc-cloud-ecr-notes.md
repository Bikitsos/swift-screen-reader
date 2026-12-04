# JCC Cloud ECR API: notes for the real card terminal

Notes taken on 2026-12-01 from the test environment's Swagger documentation, for replacing the
simulated terminal in [payment.py](../src/swift_screen_reader/payment.py) with JCC's terminals.

- Swagger UI: https://devapihub.test-jcc.com.cy/swagger/index.html
- OpenAPI spec (3.0.4): https://devapihub.test-jcc.com.cy/swagger/v1/swagger.json (a copy is saved next to
  these notes as [jcc-cloud-ecr-swagger.json](jcc-cloud-ecr-swagger.json))
- Files received from JCC (Postman collection, Postman environment, example request body): redacted copies in
  [docs/jcc/](jcc/), originals with credentials in `docs/private/` (git-ignored)
- API: "JCC Cloud ECR API" v1: "A Web API for managing transactions on POSs connected over the Cloud ECR solution"
- Base URL (test): `https://devapihub.test-jcc.com.cy/ecrms/api/v1`
- The production URL is not in the spec; ask JCC.

How it works: we never talk to the card terminal directly. We POST the transaction to JCC's cloud; JCC
pushes it to the terminal (identified by its 12-digit Terminal Id), the cardholder pays on the terminal,
and the terminal's answer comes back through the cloud.

## Endpoints

| Method | Path | Use for us |
| --- | --- | --- |
| POST | `/Transaction/NewTransaction` | Start a payment (and refunds, voids, close batch, ...) |
| GET | `/Transaction/GetTransaction?id={guid}` | Poll a transaction until the terminal has answered |
| GET | `/Merchant/GetActiveTerminals` | List the merchant's terminals, for a picker in the Payment page |
| GET | `/Health/Get` | Connection check. Answered **without authentication** (tested: 200, all components "Healthy") |
| PUT/GET/POST/DELETE | `/AppSecrets/...` | Manage the AppId/AppSecret pair (admin; not needed by the app) |
| POST/GET | `/Health/...LoadTest...` | JCC's internal load test. **Never call** |

Every call except `Health/Get` answers `401 Unauthorized` / `403 Forbidden` without valid authentication.

## Authentication: HMAC

Confirmed from JCC's Postman collection ([docs/jcc/](jcc/), pre-request script of the "ECR API" folder):

```
Authorization: hmacauth {appId}:{signature}:{nonce}:{timestamp}

timestamp = Unix time in MILLISECONDS (moment().valueOf())
nonce     = random UUID v4 (e.g. 3f2b...-....), new for every request
uri       = encodeURIComponent(FULL request URL incl. scheme, host and query).toLowerCase()
            e.g. "https%3a%2f%2fdevapihub.test-jcc.com.cy%2fecrms%2fapi%2fv1%2ftransaction%2fnewtransaction"
bodyHash  = base64( SHA-256( exact body string sent ) )      -- "" when there is no body (GET)
raw       = appId + METHOD + uri + timestamp + nonce + bodyHash   (METHOD upper case, e.g. "POST")
signature = base64( HMAC-SHA256( key = base64decode(appSecret), message = UTF-8(raw) ) )
```

Implementation notes:
- Hash **exactly the bytes we send** (serialize the JSON once, hash it, send that same string).
- `encodeURIComponent` leaves `A-Z a-z 0-9 - _ . ! ~ * ' ( )` unencoded; in Python use
  `urllib.parse.quote(url, safe="-_.!~*'()").lower()`. Lower-casing happens **after** encoding (`%2F` → `%2f`).
- The secret is the base64 text of a GUID; the HMAC key is the decoded bytes (i.e. the GUID's ASCII text).
- The `/AppSecrets/*` endpoints use a different login: an OAuth2 client-credentials bearer token from the
  JCC Identity Server (`{tokenIdentityServerBaseUrl}/connect/token`, client `cloudECR`, scope `api.cloudECR`).
  That is JCC's internal API for managing secrets; the app does not need it.
- Callbacks from JCC to our `callbackURL` are HMAC-signed too, so we'd need to verify them the same way.
- The AppSecret is a credential: store it encrypted (Windows DPAPI), never in `settings.json` as plain text
  and never in logs.

## Test environment (from JCC's Postman environment and Body.txt)

| Item | Value |
| --- | --- |
| Base URL | `https://devapihub.test-jcc.com.cy/ecrMS` + `/api/v1/...` (same as the Swagger server `.../ecrms/api/v1`) |
| appId | `0001100049` (also listed as the Ingenico appId); a Verifone test appId `895623` also exists |
| appSecret | in the original environment file only: `docs/private/Cloud Enviroment.json` (not committed) |
| Test terminal | `000110004964` (Body.txt) |
| Example call | Body.txt: Payment of `41` with `"posSimRespType": "A"` (dummy approval), `runAsync: false`, `systemId: "13"`, `prepareReceiptIndicator: true` |

The committed copies in [docs/jcc/](jcc/) have all secrets replaced with `<redacted>`. The originals are kept
in `docs/private/`, which is git-ignored. Never commit them: the repository is public.

## NewTransaction request

```json
{
  "systemId": "261201102118",
  "terminalId": "000025901009",
  "transactionType": "Payment",
  "runAsync": false,
  "posSimRespType": null,
  "payload": { "amount": 7.00, "currencyCode": "978", "language": "en", "prepareReceiptIndicator": false }
}
```

| Field | Rules | What we send |
| --- | --- | --- |
| `systemId` | required, **digits only, 1-12**, padded with zeros by JCC. "ECR / Merchant unique transaction Id" | Must be unique per transaction. Our transaction ids (`screenshot_20261126_085616_645`) are not numeric. Use e.g. `YYMMDDhhmmss` (12 digits), or a stored counter |
| `terminalId` | required, **exactly 12 digits**, from JCC | New setting; filled from `GetActiveTerminals` |
| `transactionType` | required enum | `Payment` (others below) |
| `runAsync` | optional, default **sync** | See "Sync, async, callback" |
| `callbackURL` | optional; when set, `runAsync` is ignored | Not usable without a public HTTPS address; skip |
| `posSimRespType` | **test environments only**: `"A"` = dummy approval, `"D"` = dummy decline; the terminal is not contacted | Lets us test approved and declined flows **without a terminal**. Add a setting for it |
| `payload.amount` | double, 0.01-99999.99, required for Payment | The OCR amount. Never send 0 (we already stop at 0.00) |
| `payload.currencyCode` | **ISO 4217 numeric**, 3 digits; if missing the terminal may ask | `978` for EUR (our setting is "EUR": map it) |
| `payload.tipAmount`, `cashBackAmount` | optional, 0.01-99999.99 | not used |
| `payload.cashierId` | max 4 chars | could pass a cashier id later |
| `payload.language` | `el` / `en` | setting (Greek or English on the terminal) |
| `payload.prepareReceiptIndicator` | false = receipt returned, **not printed** by the terminal; true = terminal prints it | decide with the merchant |
| `payload.origReferNumber` | 0-9999, original receipt number; required for Void, VoidPreAuth, Reversal | needed if we add voids |
| `payload.password` | digits, max 16; optional for Refund, Void, VoidPreAuth, Reversal, CloseBatch | merchant password; store like the AppSecret |

Other payload fields (installments, hotel room/check-out, car rental agreement, EAC, BOC loyalty,
tokens, SMS/email receipts, DCC alert support, BIN on receipt, encrypted PAN, CVM results) are not
needed for a bakery POS.

### Transaction types

`Payment`, `PurchaseWithInstallments`, `PreAuth`, `OfflineSale`, `Refund`, `Void`, `Reversal`,
`CloseBatch`, `PrintReceipt`, `Completion`, `GetTotals`, `VoidPreAuth`, `AccountVerification`,
`CheckConnection` (and `Unknown`).

Useful later: `CheckConnection` (is the terminal reachable? could run at startup), `Void`/`Reversal`
(undo a payment the POS didn't record), `CloseBatch` and `GetTotals` (end of day), `Refund`.

## Sync, async, callback

- **Sync (default)**: the API waits **up to 30 s** for the terminal. If the terminal answers in time:
  `200` with the full result. Otherwise: `202` with only `{ "id": "<guid>", "systemId": "..." }`.
- **Async** (`runAsync: true`): always `202` with the id straight away.
- After a `202`, poll `GET /Transaction/GetTransaction?id=<guid>`: `202` = the terminal hasn't finished, `200` = done.
- A card payment can easily take more than 30 s (customer finds the card, PIN, ...), so always handle the
  `202` + polling path, even in sync mode. Poll about every 1-2 s, with an overall time limit.
- "The timeout between each POS request is **180 seconds**, in the cases where the POS has not yet responded
  for the previous transaction request": a terminal that hasn't answered blocks new requests for up to 3 min.
  Our "one transaction at a time" lock already fits; keep the payment screen up until it resolves.

## Response (200, `TransactionCreated`)

```
id               GUID of the Cloud ECR transaction   -> keep it (logs, .json, GetTransaction, support)
systemId, terminalId, transactionType, payload       (echo of the request)
results[]        "The Response from POS"
  sequenceId, systemId, transactionType
  responseCode   unified code (table below)          -> decides approved / declined
  errorCode      text; null when successful
  status         e.g. "Success"
  transactionResponse:
    terminalNo, batchNo, receiptNo, authCode, rrnFinancialAuthorization,
    responseCode, responseTextMessage, hostResponse,
    finalAmount, netAmount, modifiedAmount, currencyCode,
    accountNumber (last 4 digits), expiryDate, cardholderName, cardProduct, entryMode,
    dateTime, transactionReceiptTicket (receipt text), merchantName, address, vatRegNo, mcc,
    dcc*, loyalty*, gift*, boc*, cashbackAmount, tokenNo, cvmResults, panEncrypted, track2Data, pinValue,
    settleTransactionID, posVersion
```

- `results` is an array: read the last (or only) entry; check how intermediate messages appear (code `CA`).
- Save into our `.json`: `id`, `responseCode`, `status`, `errorCode`, `authCode`, `receiptNo`,
  `rrnFinancialAuthorization`, `batchNo`, `terminalNo`, `finalAmount`, `cardProduct`, `entryMode`,
  `accountNumber` (last 4 only), `responseTextMessage`, `transactionReceiptTicket`.
- **Never save or log** `track2Data`, `pinValue`, `panEncrypted`, `expiryDate`, `cardholderName`, `cvmResults`.
- **Amount format to check**: the examples send `amount: 15000.0` / `2000.0` and get back `finalAmount: "150"` /
  `"20"`, and `900.0` gives `"5"`. The schema says `amount` is in euros (0.01-99999.99) and the examples look
  inconsistent, so confirm with JCC whether `finalAmount` is in cents, euros, or ignores decimals. Compare it
  with what we sent and treat a mismatch as an error to log.

## Unified response codes

The source of truth is `CODES` in `src/swift_screen_reader/jcc.py`; this table is generated from it.
Only approval codes count as paid. Codes that mean success for another operation (handshake, close batch,
PAN capture, admin), `ZZ` and any code not in the list are **unknown**: the payment may have gone through, so
the operator is told to check the terminal and nothing is retried automatically. Partial approval (`04`)
shows the paid and remaining amounts. Every failure screen also shows `Code xx · Ref <systemId>` for support.

| Code | Outcome | JCC meaning | Operator screen |
| --- | --- | --- | --- |
| `00` | approved | Online approved | **Transaction successful** |
| `01` | approved | Offline approved | **Transaction successful** |
| `70` | approved | Online approved (loyalty/gift) | **Transaction successful** |
| `71` | approved | Offline approved (loyalty/gift) | **Transaction successful** |
| `04` | partial | Partial approval | **Partially paid** |
| `10` | declined | Declined by the card issuer | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `12` | declined | Offline declined (not allowed) | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `13` | declined | Offline declined (installments) | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `17` | declined | Balance not available | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `20` | declined | Magnetic stripe not allowed | **Use the card's chip**: Insert the card (chip) or tap it, instead of swiping. Nothing was charged; try again. |
| `21` | declined | Card number does not match | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `22` | declined | Chip card removed too early | **Card removed too early**: Insert the card again and leave it in until the terminal says so. Nothing was charged; try again. |
| `30` | declined | Cancelled on the terminal | **Payment cancelled**: The payment was cancelled on the card terminal. Nothing was charged. |
| `31` | declined | Terminal timeout | **Payment timed out**: Nothing was charged. Try the payment again. |
| `32` | declined | No card presented in time | **No card presented**: The customer did not present a card in time. Nothing was charged; try again. |
| `72` | declined | Online declined (loyalty/gift) | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `73` | declined | Offline declined (loyalty/gift) | **Card declined**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `81` | declined | Loyalty card not accepted | **Card not accepted**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `90` | declined | Terminal returned to its menu | **Payment cancelled**: The card terminal left the payment (menu). Nothing was charged; try again. |
| `95` | declined | Card reader busy / card still inserted | **Card reader busy**: Remove any card from the terminal, then try again. Nothing was charged. |
| `EC` | declined | Expired card | **Card expired**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `NF` | declined | Local card or currency conversion not allowed | **Card not accepted**: Ask the customer for another card or another way to pay. Nothing was charged. |
| `11` | error | Batch must be closed | **Card terminal needs end of day**: The terminal's batch must be closed (end of day) before it takes payments. Nothing was charged. A manager should close the batch on the terminal. |
| `14` | error | No matching transaction / already voided | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `16` | error | Close batch failed | **Card terminal problem**: Nothing was charged. A manager should check the card terminal and the JCC settings. |
| `18` | error | Bank host not available | **Bank not reachable**: The terminal could not reach the bank. Nothing was charged. Try again in a moment, or use another way to pay. |
| `19` | error | Merchant or terminal id not available | **Card terminal not set up**: Nothing was charged. A manager should check the card terminal and the JCC settings. |
| `27` | error | Cashback amount exceeded | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `28` | error | Cashback not allowed | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `29` | error | Cashback not supported | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `40` | error | No connection | **No connection**: The card terminal has no connection. Nothing was charged. Check its network and try again. |
| `80` | error | Invalid loyalty flag | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `94` | error | Request field format error | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `96` | error | Card reader possibly tampered | **Card terminal security alert**: Stop using this card terminal and call JCC support. Nothing was charged. |
| `97` | error | Card reader disconnected | **Card reader disconnected**: Check the card terminal's cables and power, then try again. Nothing was charged. If it keeps happening, call JCC support. |
| `98` | error | Unknown transaction or auth code | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `99` | error | Cashier request format error | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `ID` | error | Invalid transaction data | **Payment request rejected**: Nothing was charged. Use another way to pay and call JCC support. |
| `IM` | error | Invalid security code (MAC) from the bank | **Card terminal problem**: Nothing was charged. Use another way to pay and call JCC support. |
| `IS` | error | Currency data error | **Payment request rejected**: Nothing was charged. A manager should check the card terminal and the JCC settings. |
| `02` | unknown | Already completed | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `05` | unknown | Handshake approved (not a payment answer) | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `06` | unknown | Card number captured (not a payment answer) | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `07` | unknown | Admin approved (not a payment answer) | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `15` | unknown | Close batch succeeded (not a payment answer) | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `50` | unknown | Hold: payment result timeout | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `51` | unknown | Currency conversion (DCC) alert | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `53` | unknown | BOC loyalty alert | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `54` | unknown | Cashback alert | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `CA` | unknown | Card accepted, no final answer | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |
| `ZZ` | unknown | Unknown error on the terminal | **Payment status unknown**: Check the card terminal: if it shows the payment as approved, finish the sale on the POS. Do not charge again. Home → Check payment again asks JCC later. |

## HTTP errors

| HTTP | Example | App outcome and screen |
| --- | --- | --- |
| `400` | `{"SystemId": ["The SystemId field is required."]}` | failed, **Payment request rejected** (a manager checks the settings); nothing charged |
| `404` | `{"TerminalId": ["TerminalId was not found or you do not have the authority to access it."]}` | failed, **Payment request rejected** |
| `401` / `403` | wrong AppId/AppSecret or signature | failed, **Card payments not set up** (check App Id and secret) |
| `500` (on a payment) | `"Inernal server error"` (sic) | **unknown**: the server may have failed after passing the payment on |
| no connection before sending | DNS failure, connection refused | failed, **No connection to JCC**; nothing charged |
| connection lost / no answer after sending | timeout, reset | **unknown**, re-checkable when a transaction id was received |
| settings incomplete | no App Id, secret or 12-digit Terminal Id | failed, **Card payments not set up**; nothing is sent |

## Status (2026-12-01): implemented

The plan below is implemented in `jcc.py`, `payment.py` (`JccTerminal`), `secrets_store.py` and the Payment page,
and tested against the JCC **test** environment with test mode (approve and decline), plus a local fake server
for slow answers, no answer, partial approval, HTTP 400/401, connection refused and re-checks.

Learned while testing against the real test API:
- JCC's API is behind **Cloudflare, which rejects Python's default `Python-urllib` User-Agent** (HTTP 403, even
  for `Health/Get`). We send `SwiftScreenReader/<version> (Windows)`.
- **HTTPS certificate on a fresh POS:** JCC's certificate (`*.test-jcc.com.cy`, Thawte G5 TLS RSA4096 SHA384 2022 CA1)
  chains to DigiCert TLS RSA4096 Root G5 / **DigiCert Global Root CA**. Windows downloads root certificates only
  when its own APIs first need them, and Python only reads roots already in the store, so a POS that never
  needed that root failed with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`. The app now
  verifies through Windows itself (`truststore`, like a browser: fetches missing roots, trusts company or
  antivirus roots), falling back to Mozilla's root list (`certifi`). Verification is never disabled.
- The HMAC recipe from the Postman collection is correct: GET (terminal list) and POST (payments) are accepted.
- **`finalAmount` is in cents**: a payment of 7.00 comes back as `"700"`, 14.00 as `"1400"` (question 3 answered).
- **Tips**: the app never sends `tipAmount`; the customer adds a tip on the terminal and JCC returns **the tip
  itself** in `modifiedAmount` or `netAmount` (cents), depending on the terminal (confirmed by the merchant).
  Without a tip, test-mode answers give `finalAmount` = `modifiedAmount` = the amount sent and `netAmount` = `"0"`
  (also for declines). Rule (approved payments only): the first of `modifiedAmount`, `netAmount` that is above 0
  and not equal to the amount sent or `finalAmount` is the tip; otherwise a `finalAmount` above the amount sent
  is a total with tip. Saved as `payment.tip` and `payment.charged` (= amount + tip). A smaller `finalAmount` on
  an approval is logged as `amount_mismatch`.
- Test-mode answers fill `responseTextMessage` with the placeholder text "Response Text Message"; it is ignored.
- Test-mode answers include a sample receipt text (`transactionReceiptTicket`) with a masked card number.

Still to test with a real test terminal: a real card payment, cancel on the terminal (`30`), card removed (`22`),
timeouts (`31`/`32`), a payment taking longer than 30 s (202 + polling), and what `results` contains when there
are intermediate messages.

## Plan for the app

1. **`JccCloudTerminal(PaymentTerminal)`** in a new `jcc.py`, registered in `TERMINALS` and `create_terminal`.
   - `charge()` already runs on a worker thread and must not raise: map every outcome to `PaymentResult`
     (`APPROVED` / `DECLINED` / `ERROR`, message, `auth_code`, `terminal_reference` = Cloud ECR `id`).
   - Use `urllib.request` from the standard library (no new dependency) with timeouts and the HMAC header.
   - Flow: POST NewTransaction (sync) → if `202`, poll GetTransaction every 1.5 s until `200` or an overall limit
     (about 190 s, beyond JCC's 180 s) → map `responseCode`.
   - Extend `PaymentResult` with the response code, receipt number, RRN, card product, final amount and receipt
     text, and save them in the transaction `.json`.
2. **Payment page settings**: environment (Test / Production base URL), AppId, AppSecret (stored with DPAPI),
   Terminal Id (with a "Load terminals" button using `GetActiveTerminals`), language (el/en), print receipt on
   terminal yes/no, test mode `posSimRespType` (off / always approve / always decline), "Test connection"
   (`Health/Get` + `CheckConnection`).
3. **systemId**: 12-digit unique numeric id per transaction (e.g. `YYMMDDhhmmss`, adding a suffix if two land
   in the same second); log it next to our transaction id.
4. **Currency**: map our setting to ISO 4217 numeric (`EUR` → `978`).
5. **Payment screen**: keep "Processing payment..." up while polling and show "Follow the instructions on the
   card terminal". Show the decline reason from the code table. Treat `04` partial approval specially.
6. **Unclear outcome** (network error or time limit after the request was sent): never assume approved or
   declined. Keep the transaction id, show "Payment status unknown: check the terminal", don't press the POS
   button, and offer a re-check (GetTransaction) from the Home page.
7. **Testing without a terminal**: `posSimRespType` `A` and `D` on the test environment cover the approved and
   declined screens; then a real test terminal for timeouts, user break (`30`), card removed (`22`) and
   partial approval (`04`).

## Questions for JCC

1. ~~The exact HMAC signature recipe~~: answered by the Postman collection (see Authentication). Still ask for one
   worked example (raw string and expected signature) to unit-test our implementation against.
2. ~~Test credentials and a test Terminal Id~~: received (see Test environment). Still needed: the production base URL
   and production credentials.
3. ~~The unit of `finalAmount`~~: cents (confirmed on the test environment).
4. Whether `results` can hold several entries (intermediate `CA`?) and which one is final.
5. What happens with a repeated `systemId` (code `02`?), and whether it must be unique per terminal, per day or forever.
6. Recommended polling interval and limits for GetTransaction.
7. Whether a callback URL is required for certification, or polling is acceptable.
