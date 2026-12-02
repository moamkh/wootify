# Bale PV shared-contact cards

Bale Web shared contacts use the same Message field 7 application wrapper as
location shares: nested field 1 contains UTF-8 JSON with this shape:

```json
{
  "dataType": "contact",
  "data": {
    "contact": {
      "name": "Shared Person",
      "phones": ["+989120000000"],
      "emails": ["shared@example.com"]
    }
  }
}
```

This was verified against Bale Web `index.3c7aa52c16.js`,
`static/js/async/MainRoutes.cc0e32f0e4.js`, and `Chat.adf1b16fbd.js`.

`bale_pv_connector.update_parser` now accepts only the exact `contact`
discriminator, validates the nested object and string arrays, trims and
order-preserving deduplicates phone/email values, and renders a readable text
card. Invalid JSON, invalid UTF-8, missing fields, wrong field types, and empty
cards remain non-displayable service notices. Direct and forwarded cards use
the same decoder; forwarded content retains its original message ID, forward
source ID/date, and `Forwarded ...` prefix.

The shared person is message content, not the event sender. The parser and
adapter do not populate the sender `contact` field from the card, so bridge
contact creation and group sender contacts cannot adopt the shared person's
name, phone, or email. Existing message-ID deduplication continues to use the
outer Bale RID.

Focused coverage is in `packages/bale-pv-client/tests/test_update_parser.py`
and `backend/tests/test_update_parser.py`.
