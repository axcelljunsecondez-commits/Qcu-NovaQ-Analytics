# Welcome token credit implementation

1. Add true nullable expiry for welcome ledger entries and preserve the existing expiration requirement for other entries. Use the existing account-and-campaign uniqueness constraint to enforce one welcome credit per account.
2. Add an authenticated owner action to grant the fixed amount and include the credit in owner and recipient token history. Keep existing admin grant inputs and expiration rules.
3. Add a separate owner control with recipient review and localized history labels. Verify ineligibility, repeated requests, balance, privacy, account isolation and the existing expiring grants.
4. Add durable automatic issuance and per-IP quota decisions at verified email and Google sign-up. Preserve the existing registration and sign-in responses. Include pending credits in owner review and the recipient's token page. Test concurrent awards, rolling expiry, repeated sign-in and owner approval.
5. Test the migrations from the released ledger with existing rows. Publish the schema and application through the normal production release process before issuing credits to the eligible live accounts.

Automatic issuance is off by default. Enable `NOVAQ_AUTO_WELCOME_CREDIT_ENABLED` with `NOVAQ_OWNER_TOKEN_GRANTS_ENABLED` and signed Pages ingress in production. Configure a dedicated, stable `NOVAQ_WELCOME_IP_HMAC_SECRET` through the deployment secret settings. Changing the key resets the active IP quota window. The current cleanup clears expired identifiers when the corresponding network is evaluated again.
