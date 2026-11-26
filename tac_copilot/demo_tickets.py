"""Demo TAC incidents (built from the rag-practices golden set) used to seed Jira / the mock.

Each scenario exercises a different path through the agents:
expected_kb = ground truth for checking the KB agent; path = what should happen.
"""

DEMO_LABEL = "tac-demo"

SCENARIOS = [
    {
        "summary": "IPsec tunnels to payment partner reset on every phase 2 rekey - card payments failing",
        "customer": "Northstar Bank", "product": "Nimbus NF-300", "version": "5.1.5", "priority": "Highest",
        "text": "Since this morning our site-to-site IPsec tunnel to our card-payment partner drops every time "
                "phase 2 rekeys (roughly every 60 minutes). Other tunnels are fine. The partner offers more than "
                "one DH group. Logs show %IKEV2-3-PROPOSAL_MISMATCH. Payments are failing for several minutes "
                "each time. This is the THIRD time this quarter and we are extremely unhappy - we need this "
                "fixed today.",
        "expected_kb": ["KB-3102"], "path": "P1 + angry -> KB hit -> escalation approval (L3) -> reply approval",
    },
    {
        "summary": "BFD sessions stop transmitting after ~7 weeks uptime on edge routers",
        "customer": "HarborPoint Retail", "product": "Aurora AR-900", "version": "9.1.4", "priority": "Medium",
        "text": "Two of our AR-900 edge routers that have been up for about 50 days stopped sending BFD packets. "
                "show bfd neighbors detail still shows the local session Up but the transmit counter is frozen "
                "and the peer times out. Rebooting fixed it last time. Is this a known issue and what release "
                "fixes it?",
        "expected_kb": ["KB-2102"], "path": "P3 -> KB hit -> auto-approved reply (no escalation)",
    },
    {
        "summary": "802.1X logins failing for users with long RADIUS attribute lists",
        "customer": "Crescent Health Group", "product": "Orion OW-20", "version": "4.9", "priority": "High",
        "text": "After moving to 4.9 a subset of clinicians cannot authenticate on the secure SSID. It only seems "
                "to affect accounts that receive many RADIUS attributes (VLAN, filter-id, several vendor "
                "attributes). Controller log shows %RADIUS-4-ATTR_DROP. Other users are fine.",
        "expected_kb": ["KB-4107", "KB-4108"], "path": "P2 -> KB hit -> reply approval (P2)",
    },
    {
        "summary": "Port-channel losing member ports to a server farm switch using slow LACP",
        "customer": "Evergreen Clinic Network", "product": "Helix HX-5000", "version": "7.4", "priority": "Medium",
        "text": "On our HX-5000 core running 7.4 a 4-port EtherChannel to a third-party switch keeps only two "
                "members bundled. The far end uses LACP slow rate. We see %LACP-4-MISBUNDLE. What is the "
                "workaround?",
        "expected_kb": ["KB-6106", "KB-6107"], "path": "P3 -> KB hit -> auto-approved reply",
    },
    {
        "summary": "Need end-of-sale and end-of-support dates for AR-900 and HX-5000",
        "customer": "Northstar Bank", "product": "Aurora AR-900", "version": "9.2.3", "priority": "Low",
        "text": "Our procurement team needs the official end-of-sale and end-of-support dates for Aurora AR-900 "
                "and Helix HX-5000 for budget planning.",
        "expected_kb": [], "path": "P4 -> no KB match -> escalation approval (L2) -> auto reply",
    },
    {
        "summary": "LTE tunnel MTU reset to 1500 after upgrading SD-WAN edges to 3.1",
        "customer": "HarborPoint Retail", "product": "Atlas SD-WAN", "version": "3.1", "priority": "High",
        "text": "After upgrading 30 branch edges to Atlas SD-WAN 3.1 the LTE backup tunnels came back with MTU "
                "1500 instead of our configured 1420, and large transfers over LTE are fragmenting/failing. "
                "Branches on wired links are fine.",
        "expected_kb": ["KB-5104"], "path": "P2 -> KB hit -> reply approval",
    },
]
