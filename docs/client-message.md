# Client Message to Head of Operations (≤250 words)

Hi,

Next week we will have a safe first version of the support agent for Aurora, ByteKart, and GreenLeaf. It will answer common order and policy questions in Bangla, English, and Banglish, look up orders, cancel or change addresses where policy allows, request refunds, and hand complex cases to your team. Any refund above BDT 2,000 will go to an authenticated human for approval. We are enforcing brand separation, verified-customer checks before changes, policy effective dates, duplicate/out-of-order message handling, audit records, and safe fallback if the model is unavailable.

It will not yet handle everything. Automatic refunds above BDT 2,000, live photo-damage and Bangla voice checks, and external alerting will not be ready next week. Our vision and voice bonus interfaces currently fail safely to manual review or ask the customer to resend text; they are not live certified providers. We also have not completed a production payment-provider reconciliation, a customer enrollment/OTP flow, or capacity tests for 200 brands and one million messages a day. The data export also contains duplicates, invalid rows, and quarantined orders that need operational ownership.

We can run manual approval and the safe v1 in staging for your team to try, and we are preparing deployment, load, crash-recovery, and evaluation evidence. We recommend shipping only the safety-critical scope first; promising full autonomy next week would put refunds and customer data at risk. I will share the runbook and a short demo so your team can verify the behavior before rollout.

Best,
Engineering
