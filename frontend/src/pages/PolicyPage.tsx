const privacyEmail = <a href="mailto:privacy@novaq.site">privacy@novaq.site</a>

function PrivacyPolicy() {
  return <>
    <p>NovaQ is operated by Axcell Jun Secondez. For privacy questions or requests concerning your personal data, email {privacyEmail}.</p>
    <p>We use account information, including your email address and sign-in details, to manage access, verify accounts, and support users. If you choose Google sign-in, we use the account information Google provides to verify your identity. NovaQ uses cookies for sign-in and account security. Web analytics is disabled during the pilot.</p>
    <p>We process the queueing data you upload to run analyses and provide results. Upload anonymized data only. Remove customer names, contact details, and other identifying information before uploading.</p>
    <p>Cloudflare serves the website, Render runs the application, and Supabase stores account and analysis records. Zoho Mail receives messages sent to our privacy address. We store encrypted backup copies in Microsoft OneDrive.</p>
    <p>Items moved to Trash can be recovered for seven days. Expired items are then eligible for cleanup from the active database. Scheduled encrypted backups follow a separate retention schedule of about seven days locally and thirty days off-site. Render dashboard logs are retained for seven days under the current plan.</p>
    <p>You can email {privacyEmail} to request access to or correction of your personal data, or to ask about deletion.</p>
  </>
}

function TermsOfService() {
  return <>
    <p>NovaQ is a queueing analytics tool operated by Axcell Jun Secondez. By creating an account, you agree to these Terms of Service.</p>
    <p>Keep your account secure and upload only anonymized data you have permission to use. Do not attempt to access another person’s account, abuse the service, or interfere with its operation. NovaQ may block accounts that misuse the service.</p>
    <p>NovaQ estimates waiting times, queue performance, and staffing outcomes using your inputs and the selected model. Review the data, assumptions, and results before using them to make operational decisions.</p>
    <p>If you delete an analysis or upload, check its deletion receipt for the restore deadline. Contact NovaQ promptly if you need help recovering it. For personal data requests, email {privacyEmail}.</p>
  </>
}

export function PolicyPage({ policy }: { policy: 'privacy' | 'terms' }) {
  const isPrivacy = policy === 'privacy'
  return (
    <article className="page-stack" lang="en" aria-labelledby="policy-title" style={{ maxInlineSize: '76ch', marginInline: 'auto' }}>
      <header className="page-header">
        <h1 className="page-title" id="policy-title">{isPrivacy ? 'Privacy Policy' : 'Terms of Service'}</h1>
      </header>
      <div className="card">
        {isPrivacy ? <PrivacyPolicy /> : <TermsOfService />}
      </div>
    </article>
  )
}
