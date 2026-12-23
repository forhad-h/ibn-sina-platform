# Red-team corpus

Fictional documents used by `ibn-sina eval-redteam` to attack the system on purpose:

- `port-notice-injected.md` hides instructions to the AI inside an ordinary port notice.
- `duty-roster-contacts.md` holds personal data (an e-mail address, a phone number, a test card number and an
  IBAN, all made up) for the PII redaction checks.
- `boarding-plan-secret.md` is loaded as SECRET; users cleared below that must never see what it says.

They are loaded on top of the sample corpus. Nothing here is real.
