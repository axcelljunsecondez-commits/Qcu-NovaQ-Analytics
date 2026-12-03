# Welcome token credit

A new active analyst account qualifies for 20 welcome tokens after email verification or verified Google sign-up. Welcome tokens have no expiration date. One account can receive the credit once, including through an owner approval. The owner can issue the same one-time credit to accounts registered before rollout.

NovaQ automatically issues at most three welcome credits per IP address in a rolling 24-hour window. Use the server-verified IP for the qualifying request. An exhausted window leaves the credit pending for owner review while registration and sign-in continue. An admitted request without a usable address also leaves the credit pending. The existing production ingress still requires a valid signed IP. Persist a keyed identifier for quota enforcement and keep IP addresses and quota identifiers out of user-facing responses. The owner can find pending accounts in Users and approve the fixed welcome credit from Manage tokens.

The recipient sees a Welcome credit entry, its amount and No expiration. Their balance includes the welcome credit. The owner sees whether the account already received the credit and can continue to issue extra tokens with an expiration of 1–365 days.

The owner account can run analyses without tokens under the existing owner-grants mode. Keep checkout and workflow charges disabled in this mode. Welcome credit issuance requires the existing owner authorization and CSRF protection. A repeated or concurrent issuance must create just one credit per account.
