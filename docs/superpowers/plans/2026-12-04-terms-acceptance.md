# Signup Terms acceptance plan

1. Add nullable account acceptance fields and an invariant requiring the version and timestamp together. Preserve existing users through an additive migration and verify upgrade from the current welcome-credit schema.
2. Require the current Terms version in email registration and on the Google new-account branch. Save a server-generated UTC timestamp with the new account. Preserve email privacy, verified Google linking, existing accounts, and welcome-credit behavior.
3. Add the accessible unchecked checkbox to email signup and the new-account Google retry. Pass the accepted version through the normal client. Translate labels and feedback in English and Filipino.
4. Verify signup, migration, nonce replay, existing users, and welcome credits. Run applicable backend and frontend gates and independent review before local completion.
