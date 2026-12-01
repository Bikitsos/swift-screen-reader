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

Approved (show "Transaction successful", then press the POS button):

| Code | Meaning |
| --- | --- |
| `00` | Online Approved |
| `01` | Offline Approved |
| `02` | Already Completed (check: probably a repeated `systemId`) |
| `04` | **Partial Approval**: less than the full amount was approved. Do **not** treat as fully paid; show the approved amount and ask the operator |
| `70` / `71` | Online / Offline Approved (Loyalty / Gift) |

Declined or failed (red screen, operator taps):

| Code | Meaning |
| --- | --- |
| `10` | Online Declined |
| `12` / `13` | Offline Declined (not allowed / installments) |
| `17` | Balance not available |
| `18` | Handshake declined / host not available |
| `22` | Chip card removed |
| `30` | User break (cancelled on the terminal) |
| `31` | Console timeout |
| `32` | Card presence timeout / not delivered |
| `40` | No connection, try again |
| `72` / `73` | Online / Offline Declined (Loyalty / Gift) |
| `EC` | Expired card |
| `NF` | Local card or DCC not allowed |
| `ZZ` | Unknown error |

Setup or technical problems (log in detail; the message should tell the operator to call support):
`11` batch status error / **close batch needed**, `16` close batch failed, `19` external MId/TId not available,
`94` request field format error, `95` SCR slot busy, `96` SCR possibly tampered, `97` SCR disconnected,
`98` unknown transaction/function or auth code, `99` cashier request format error, `IM` invalid MAC from host,
`ID` invalid void data, `IS` currency data.

Intermediate / informational: `CA` card accepted (before going online), `50` hold (reset payment result timeout),
`51` DCC alert, `53` BOC loyalty alert, `54` cashback alert, `05` handshake approved, `06` PAN capture
succeeded, `07` admin approved (keep alive), `15` close batch succeeded.

## HTTP errors

- `400`: validation, e.g. `{"SystemId": ["The SystemId field is required."]}`. Show the field messages
- `404`: e.g. `{"TerminalId": ["TerminalId was not found or you do not have the authority to access it."]}`
- `401` / `403`: wrong AppId/AppSecret or signature
- `500`: `"Inernal server error"` (sic)

## Status (2026-12-01): implemented

The plan below is implemented in `jcc.py`, `payment.py` (`JccTerminal`), `secrets_store.py` and the Payment page,
and tested against the JCC **test** environment with test mode (approve and decline), plus a local fake server
for slow answers, no answer, partial approval, HTTP 400/401, connection refused and re-checks.

Learned while testing against the real test API:
- JCC's API is behind **Cloudflare, which rejects Python's default `Python-urllib` User-Agent** (HTTP 403, even
  for `Health/Get`). We send `SwiftScreenReader/<version> (Windows)`.
- The HMAC recipe from the Postman collection is correct: GET (terminal list) and POST (payments) are accepted.
- **`finalAmount` is in cents**: a payment of 7.00 comes back as `"700"`, 14.00 as `"1400"` (question 3 answered).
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
