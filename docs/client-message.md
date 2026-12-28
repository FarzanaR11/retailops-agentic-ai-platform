# Client Message

Hi,

Next week we will have a safe first version of the support agent for Aurora, ByteKart, and GreenLeaf. It will answer common order and policy questions in Bangla, English, and Banglish, look up orders, cancel or change addresses where policy allows, request refunds, and hand complex cases to your team. Any refund above BDT 2,000 will go to an authenticated human for approval. We enforce brand separation, verified-customer checks before changes, policy effective dates, duplicate/out-of-order message handling, audit records, and safe fallback if the model is unavailable.

It will not handle everything. Automatic refunds above BDT 2,000, production-grade photo-damage checks, external alerting, and browser voice capture are not ready next week. Our vision and voice interfaces fail safely to manual review or ask the customer to resend text; a synthetic Bangla transcription worked, but vision is not live-certified. We have not completed a production payment-provider reconciliation, customer enrollment/OTP flow, or capacity tests for 200 brands and one million messages a day. The data export also contains duplicates, invalid rows, and quarantined orders that need operational ownership.

We can run manual approval and the safe v1 in staging, and we are preparing deployment, load, crash-recovery, and evaluation evidence. We recommend shipping only the safety-critical scope first; promising full autonomy next week would put refunds and customer data at risk. I will share the runbook and a short demo so you can verify the behavior before rollout.

Best,
Engineering
