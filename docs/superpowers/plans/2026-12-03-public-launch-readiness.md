# Public launch readiness implementation

1. Work from the current live source in an isolated checkout.
2. Keep sign-in and account creation text at full opacity as soon as the forms render. Verify contrast on mobile under both system color preferences with NovaQ's single dark theme.
3. Add front-page metadata, a share image and static search files. Verify the production build contains them.
4. Give the client router a not-found view and configure Pages to return HTTP 404 for unmatched requests while preserving valid public and app deep links.
5. Run frontend regression checks, browser checks and a local Pages routing check. Review the final diff independently before a separate release.
