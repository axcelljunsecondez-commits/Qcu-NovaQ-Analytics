# Signup Terms acceptance

A new NovaQ account requires an unchecked “I agree to the Terms of Service” checkbox with a link to the published Terms. Save the version and the UTC acceptance time together with account creation. Rejection leaves no account, verification mail, session, or welcome credit. The first tracked version identifies the Terms text published December 3, 2026.

Email registration checks the submitted version before looking up the email. Google sign-in checks it only when the verified Google identity would create a new account. If Google requires consent, show the checkbox on the sign-in page and start a fresh Google attempt after it is checked. The initial Google nonce remains single-use. Existing accounts can sign in, link Google, or resend verification as before. A new acceptance record is never inferred for an existing account.

The frontend submits the version of the Terms text included in its own build. The backend accepts only the current version. Version the text and both identifiers together when the policy changes. Do not expose acceptance records in existing account responses or change approved policy text.
