# Flower shop Jira planning reference

## Petal & Stem product brief

**Release** MVP · **Product owner** Shop owner · **Project key** FLOWER

Petal & Stem is a fictional neighbourhood florist in Bengaluru. Customers currently call or message the shop to ask what is available. Staff tally multiple conversations against the same stock. The shop needs a mobile-friendly storefront that lets a customer reserve a bouquet for pickup and gives staff one place to see and fulfil reservations.

The pickup customer wants to know the price, see what is available and leave with a reservation reference. The shop associate needs the same reservation details so they can prepare the bouquet, collect payment at the counter and handle cancellations. The owner controls what is published, counts sellable stock and approves launch.

**Launch outcome** A customer can choose a bouquet and pickup window, reserve from available stock and receive a reference. A shop associate can find the reservation, mark it ready and record collection after counter payment. During the first two weeks, the owner reviews reservation and collection counts, stock discrepancies and customer calls asking whether a reservation succeeded.

### MVP decisions

- One shop, one bouquet type per reservation and a quantity of one to five. A customer can make separate reservations for different bouquets. Staff can adjust stock and publish or hide seeded bouquets. The owner supplies product names, descriptions, images, prices, address and phone number before launch.
- Prices are final amounts in INR. Payment occurs at the counter. The MVP excludes cart, checkout payment, delivery, customer accounts, email and SMS notifications, guest self-service cancellation, receipt invoicing and promotions.
- The store uses Asia/Kolkata time. Pickup is Tuesday through Sunday, in windows starting at noon, 2 p.m. and 4 p.m., each two hours long. Offer today and the next six shop-local calendar dates, with a window selectable when its start is at least 60 minutes away. One configured store calendar includes holiday closures. The shop accepts every available time window while bouquet stock lasts.
- Stock represents units currently available to reserve across all pickup dates. A reservation immediately removes its quantity from available stock. Cancelling allows staff to return the full quantity if the bouquets are sellable. Customers call the shop to change a reservation. Staff cancel it and ask the customer to place a new one if needed.
- Shop associates use individual invited staff accounts. The owner verifies staff accounts, shop details, hours and opening stock before opening the storefront publicly.

## MVP handoff

The approved baseline is the example input below. The draft delivers one customer-facing MVP epic. Stable story IDs describe dependencies and the requirement IDs on each subtask trace the work back to the baseline.

| Phase | Stories | Outcome |
| --- | --- | --- |
| Storefront | FS-01 Browse, FS-02 Choose a window | Customers can see priced bouquets and eligible pickup windows. |
| Reservation | FS-03 Reserve, FS-04 Confirm | A reservation claims stock once and gives the customer a pickup reference. |
| Shop operations | FS-05 Sign in, FS-06 Find reservations, FS-07 Fulfil orders, FS-08 Maintain stock | Staff can secure the worklist, collect or cancel orders and keep availability accurate. |
| Release | FS-09 Deploy, FS-10 Accept and launch | The shop verifies the service on staging and runs a production smoke test before opening. |

Storefront and staff sign-in can start in parallel. Booking requires the catalog and calendar. The worklist requires stored reservations and staff access. The release engineer can prepare staging while feature work proceeds. The owner supplies shop content, opening counts, closure dates and staff accounts. The owner and the release engineer approve launch after the guest-to-staff journey, inventory and recovery checks pass.

## System instructions

Draft one epic and its stories from the actual approved requirement catalog. Use the actual idea, requirements, design and feedback as context when supplied. The flower-shop material is a worked example. Use the actual project's scope, rules and terminology for the draft.

Give every story an observable outcome, acceptance criteria and developer-ready tasks. State material dependencies in the story descriptions or planning notes. Keep frontend, backend, database, deployment and testing work visible when the actual project needs them. Assign one workstream to each task from frontend, backend, database, deployment, testing or other. Use other for in-scope work that fits none of the preceding workstreams.

Link each task to the exact approved requirement IDs it implements or verifies. Cover every approved ID across the plan. When an approved requirement specifies a workstream, include at least one linked task in that workstream. Include only approved IDs. Stay within 30 subtasks by grouping related work in the same workstream. Write one acceptance_evidence item per task acceptance criterion in the same order. Set criterion_id to null and use manual when a real automated or source binding is unavailable. Return only a JiraPlan draft. Jira creation happens after approval.

## Example user input

```json
{
  "idea": "Let customers of Petal & Stem in Bengaluru reserve a bouquet for pickup and pay at the shop, and give invited staff a private way to fulfil bookings and maintain stock.",
  "requirements": {
    "functional_requirements": [
      "[Frontend] Show published bouquets in a public catalog and detail page with name, image, description and final INR unit price.",
      "[Frontend] Show whether a published bouquet can be reserved. Keep sold-out bouquets visible with reservation disabled and remove hidden bouquets from public listings and detail links.",
      "[Backend] Offer only eligible pickup windows from the configured store calendar in shop-local time and recheck eligibility when a reservation is submitted.",
      "[Backend] Accept a guest name, Indian mobile number, bouquet, quantity, displayed unit price and pickup window. Commit reservation and stock decrement together, prevent overselling, and replay successful requests safely.",
      "[Frontend] Confirm a committed reservation with a reference, bouquet and quantity, pickup window, shop details, total due and clear pay-at-pickup instructions.",
      "[Backend] Allow invited staff to sign in and out. Enforce staff access on all staff pages and API operations.",
      "[Frontend] Give staff a pickup worklist with date and status filters, an overdue view and lookup by exact reservation reference.",
      "[Backend] Let staff mark reservations ready and collected or cancel them. Record each transition and a cancellation’s stock decision exactly once.",
      "[Backend] Let staff publish or hide a seeded bouquet and record an audited stock adjustment with a reason. Preserve existing bookings and prevent negative stock.",
      "[Database] Make reservation creation, cancellation stock returns and staff stock adjustments atomic with their record updates. Keep available quantity non-negative and prevent duplicate successful writes on retries where a request key is supplied."
    ],
    "non_functional_requirements": [
      "[Frontend] Support public and staff workflows at mobile and desktop widths. Provide labelled controls, visible keyboard focus, keyboard operation and readable errors and status messages.",
      "[Backend] Restrict staff data to authenticated staff. Exclude customer contact data from public responses and operational logs, and purge customer names, phone numbers and booking-replay data 90 days after the scheduled pickup window ends.",
      "[Deployment] Operate staging and production with separate databases and secrets, HTTPS, health checks, failure alerts, daily database backups and a rehearsed restore and rollback.",
      "[Testing] Record passing end-to-end release evidence for guest and staff workflows, failure paths and owner acceptance before opening the storefront."
    ],
    "acceptance_criteria": [
      "[Testing] Verify that a guest can reserve a bouquet and that staff can find the order, mark it ready and record collection after counter payment.",
      "[Testing] Verify stock and reservation consistency after simultaneous claims for the last unit, a dropped response followed by retry, and a cancellation with and without returning stock."
    ],
    "constraints": [
      "Use one bouquet type per reservation, one to five units and final INR prices. Collect payment at the counter. Customers call the shop for reservation changes.",
      "Use Asia/Kolkata time. Offer Tuesday through Sunday windows starting at noon, 2 p.m. and 4 p.m., each two hours long. Show today and the next six local dates, exclude configured closures and require at least 60 minutes before the start. Bouquet availability governs how many bookings can share a window."
    ]
  }
}
```

## Example assistant output

```json
{
  "epic_summary": "Launch Petal & Stem pickup reservations",
  "epic_description": "Launch a single-store storefront with priced bouquets and eligible pickup windows, an atomic guest reservation and confirmation, secure staff fulfilment and stock control, and a rehearsed production release. Customers pay at the shop.",
  "stories": [
    {
      "summary": "Browse the bouquet catalog",
      "description": "As a customer, I want to browse the shop’s bouquets and see their price and availability so I can decide what to reserve.\n\nDepends on shop-supplied catalog content and image assets.",
      "acceptance_criteria": [
        "Given a published bouquet with available stock, the list shows its name, image, unit price and availability. The detail page also shows its description and a button to reserve.",
        "Given a published bouquet with zero stock, both views show it as sold out and prevent booking. A hidden bouquet is absent from the list and its public URL returns a clear not-found page.",
        "At 360 px and desktop widths, the list and detail work without horizontal overflow. A keyboard user can reach all links and actions. Images have meaningful alternatives, and empty and failed catalog loads display an appropriate message."
      ],
      "tasks": [
        {
          "summary": "Create the bouquet catalog migration",
          "description": "Create the bouquet migration with a unique slug, product content, image and alt text, INR price in integer paise, publish state and a non-negative available quantity. Seed the supplied launch catalog and a separate test fixture with one in-stock, one sold-out and one hidden bouquet.",
          "workstream": "database",
          "requirement_ids": [
            "FR-01",
            "FR-02"
          ],
          "acceptance_criteria": [
            "The launch fixture includes published in-stock, published sold-out and hidden bouquets. The schema prevents a duplicate slug or negative stock."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Migration and launch fixture review",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Add storefront catalog and detail reads",
          "description": "Add public catalog and detail reads that filter by publish state and derive availability from current stock. Return a missing-resource response for hidden slugs. Expose a purchasable flag and enforce fresh availability on each read.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-01",
            "FR-02"
          ],
          "acceptance_criteria": [
            "The public catalog returns only published bouquets with current stock availability, and a hidden slug returns not found."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Catalog API results for seeded stock and visibility states",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build catalog and bouquet detail screens",
          "description": "Build catalog and bouquet detail routes with INR formatting, reserve and sold-out states, an empty state, an error retry and an accessible not-found view.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-01",
            "FR-02",
            "NFR-01"
          ],
          "acceptance_criteria": [
            "At 360 px width, a keyboard user can open bouquet details, distinguish available and sold-out entries, and read an accessible error after a failed request."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Narrow-screen storefront walkthrough using only the keyboard",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Pick an eligible collection window",
      "description": "As a customer, I want to choose a collection window that the shop can honour so I know when to arrive.\n\nDepends on FS-01 for the bouquet detail entry point and the owner’s shop calendar.",
      "acceptance_criteria": [
        "At 11 a.m. on an open day in Bengaluru, noon is selectable. At 11:01 a.m., the noon window is absent. Closed Mondays, configured closure dates and dates beyond the seven-day horizon are absent.",
        "A customer in a browser set to another time zone sees the same dates and times labelled as Bengaluru time. They can select a window with a keyboard. If no windows remain, the picker explains this and disables continuation.",
        "A booking request for a window that expired after selection, a window on a closure date or a fabricated slot is rejected before stock is changed."
      ],
      "tasks": [
        {
          "summary": "Implement pickup calendar and eligibility checks",
          "description": "Implement the configured shop calendar and closure dates, add the eligible-windows read endpoint, and expose the same eligibility rule to reservation creation. Return window start and end instants plus store timezone metadata.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-03",
            "CON-02"
          ],
          "acceptance_criteria": [
            "In shop time the calendar includes noon at 11 a.m., excludes it at 11:01 a.m., and rejects a closed date, a fabricated window and a window beyond the horizon."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Controlled-clock calendar and server validation results",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build date and pickup-window selection",
          "description": "Add accessible date and window controls with Bengaluru time labels, a no-windows state and a continuation control gated by a selected window.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-03",
            "NFR-01",
            "CON-02"
          ],
          "acceptance_criteria": [
            "A customer can choose a window by keyboard and sees the same Bengaluru times in another browser timezone. An empty calendar disables continuation."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Picker walkthrough in a browser configured to another timezone",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Reserve available bouquets",
      "description": "As a customer, I want to submit a pickup reservation and know immediately whether the shop can hold my bouquets.\n\nDepends on FS-01 for bouquet and price data and FS-02 for pickup eligibility.",
      "acceptance_criteria": [
        "A valid request with a name, mobile number, published bouquet, available quantity, current price and eligible window creates one Reserved booking and decrements available stock by the requested quantity. The server rejects missing or invalid input, a changed price, a hidden bouquet or a stale window with an actionable error and no stock change.",
        "Given one unit of stock and two simultaneous requests for one unit with different keys, one reservation succeeds, one returns sold out and available stock ends at zero.",
        "Retrying a successful request with the same key and payload returns the original reference even if availability later changes. Reusing a successful key with different input returns a conflict. Logging a rejected or successful request exposes neither name nor phone number.",
        "After a network interruption, the customer can retry the unchanged request using the original key. If an item sells out or the selected window expires, the form explains the issue, keeps entered contact details in memory and lets the customer revise the order."
      ],
      "tasks": [
        {
          "summary": "Persist reservations and claim stock atomically",
          "description": "Add reservations with unique public reference and request key, stored request fingerprint, bouquet and price snapshots, pickup instants, contact details and status. Make reservation insert and conditional stock decrement one transaction. Preserve the original receipt data for replay.",
          "workstream": "database",
          "requirement_ids": [
            "FR-04",
            "NFR-02",
            "FR-10",
            "AC-02"
          ],
          "acceptance_criteria": [
            "Two simultaneous attempts for the last bouquet can produce only one booking. An interrupted write commits neither the reservation nor the stock movement."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Database transaction and concurrency test results",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Validate and create guest reservations",
          "description": "Validate trimmed name of 1–100 characters, Indian mobile normalized to `+91` plus ten digits, quantity 1–5 and submitted unit price. Resolve matching replays before current availability checks. Recheck the pickup window and atomically claim only published stock at the current price. Return structured errors and exclude contact values and request bodies from logs.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-03",
            "FR-04",
            "NFR-02",
            "CON-01",
            "CON-02"
          ],
          "acceptance_criteria": [
            "Invalid details, changed prices and stale windows return actionable errors without changing stock. An unchanged successful request replay returns the same reference."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Reservation API integration results and redacted logs",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build the guest reservation form and retry flow",
          "description": "Build an accessible guest form with a price and pickup summary, inline errors and an announced submit state. Generate one request key per unchanged submission and reuse it on uncertain retries. Refresh availability and use a new key when the customer edits the order.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-04",
            "NFR-01"
          ],
          "acceptance_criteria": [
            "An unchanged retry after a lost response submits the same request key. A stale window or sold-out response preserves contact inputs while the customer revises the order."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Browser walkthrough for network retry and revised orders",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Verify booking concurrency and replay",
          "description": "Run validation, changed-price, expired-window, rollback, concurrent claims and same-key replay tests against a real database. Simulate a dropped success response in the browser, retry and verify one booking. Inspect logs for redaction.",
          "workstream": "testing",
          "requirement_ids": [
            "FR-03",
            "FR-04",
            "NFR-01",
            "NFR-02",
            "AC-02"
          ],
          "acceptance_criteria": [
            "One booking and a zero balance remain after two distinct requests race for the last unit. A dropped success response followed by retry yields one booking with the same reference."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Real-database concurrency and browser retry test report",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Show the reservation confirmation",
      "description": "As a customer, I want a reference and pickup instructions so I know what to bring and what I need to pay.\n\nDepends on FS-03 and the owner’s approved pickup address and shop phone.",
      "acceptance_criteria": [
        "On successful reservation or replay, the customer sees the same copyable reference, bouquet and quantity, shop-local pickup window, address, shop phone, total in INR and pay-at-pickup instruction.",
        "Invalid and sold-out requests display an error without a success screen. The successful customer response excludes the customer’s name and mobile number. The confirmation never asks for payment details."
      ],
      "tasks": [
        {
          "summary": "Return a public receipt for committed reservations",
          "description": "Return a receipt for booking and replay. Include the original bouquet, unit price and pickup window, derive the total from price and quantity, and use configured shop contact details. Exclude customer contact fields.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-05",
            "NFR-02",
            "CON-01"
          ],
          "acceptance_criteria": [
            "Successful and replayed reservations return the original reference, quantity, window and price total, with shop information and without guest contact fields."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Receipt payload inspection for initial booking and replay",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Display pickup instructions and total due",
          "description": "Render an accessible confirmation after a successful response. Make the reference easy to copy and show collection steps, address, shop phone and the amount due at the counter.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-05",
            "NFR-01",
            "CON-01"
          ],
          "acceptance_criteria": [
            "A successful booking displays a copyable reference, Bengaluru pickup time, address, shop phone, total in INR and pay-at-pickup instructions. An error shows no receipt."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Keyboard-accessible receipt walkthrough after success and failure",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Sign in to the staff workspace",
      "description": "As a shop associate, I want to sign in to a private workspace so customer orders are visible only to staff.\n\nDepends on the owner’s list of staff accounts and a managed identity provider available to both environments.",
      "acceptance_criteria": [
        "An invited account can sign in and reach the staff workspace. Signing out ends the session and the staff routes return to the login screen.",
        "An anonymous, expired-session or signed-in account without staff access cannot read or change any staff resource. The API returns unauthenticated or forbidden responses as appropriate, without returning reservation data."
      ],
      "tasks": [
        {
          "summary": "Configure staff identity in each environment",
          "description": "Configure the managed identity application and redirect URLs in both environments. Disable self-sign-up and provision individual staff members through the provider. Document who can grant and revoke access.",
          "workstream": "deployment",
          "requirement_ids": [
            "FR-06",
            "NFR-02"
          ],
          "acceptance_criteria": [
            "Staging and production use environment-specific redirect URLs and invited accounts. Public self-registration is disabled."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Identity provider configuration and account provisioning review",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Protect staff APIs and state changes",
          "description": "Validate sessions server-side and enforce the staff role on the staff API group. Use secure session cookies and protect state-changing operations against cross-site requests.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-06",
            "NFR-02"
          ],
          "acceptance_criteria": [
            "Anonymous, expired and non-staff sessions receive no staff data and cannot make a staff change. Invited staff can use protected operations."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Endpoint authorization results for all supported session types",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build private staff entry and sign-out states",
          "description": "Provide accessible sign-in, sign-out, expired-session and access-denied screens. Clear cached staff views when the session ends.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-06",
            "NFR-01"
          ],
          "acceptance_criteria": [
            "An invited associate can sign in by keyboard and reach staff views. Signing out clears cached staff views and redirects a fresh staff visit to sign-in."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Invited-account authentication walkthrough",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Find reservations in the pickup worklist",
      "description": "As a shop associate, I want to see orders by pickup date and status and find one from its reference so I can prepare and hand it over.\n\nDepends on FS-03 for stored reservations and FS-05 for staff access.",
      "acceptance_criteria": [
        "The worklist defaults to today in shop time. Changing the date or status returns only matching reservations, sorted by start time and then reference. Each result shows the reference, bouquet, quantity, pickup window and status. The protected detail view also shows guest name and mobile number, when retained, and the amount due.",
        "The overdue view shows Reserved and Ready reservations whose pickup window has ended, regardless of the selected date. Those orders remain actionable.",
        "An exact reference finds its reservation across pickup dates and statuses. Unknown references and empty filters display a helpful empty state."
      ],
      "tasks": [
        {
          "summary": "Index pickup filters and reference lookup",
          "description": "Add indexes for pickup time and status and use the unique reservation reference index for lookup. Compare date boundaries in shop time and query overdue orders by window end.",
          "workstream": "database",
          "requirement_ids": [
            "FR-07"
          ],
          "acceptance_criteria": [
            "The database supports deterministic chronological date and status queries, overdue queries bounded by window end, and exact reference lookup."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Migration and fixture query review",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Serve a protected pickup worklist and details",
          "description": "Add protected list, exact-reference and reservation detail operations with stable sorting. Return contact information only in authorized details and represent purged contact fields as absent.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-07",
            "NFR-02"
          ],
          "acceptance_criteria": [
            "A staff user can find the correct orders by date, status, overdue and exact reference. Guest contact appears only in the protected detail response when retained."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Worklist integration results spanning multiple statuses and dates",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build the staff worklist and reservation detail",
          "description": "Build the date, status and overdue controls, exact-reference search, result list and protected detail view. Provide usable narrow-screen layout and accessible loading, empty and error feedback.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-07",
            "NFR-01"
          ],
          "acceptance_criteria": [
            "Staff can use date, status and overdue filters, search an exact reference and open details at a narrow viewport. Empty searches display clear feedback."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Staff browser walkthrough with seeded pickup reservations",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Fulfil or cancel a reservation",
      "description": "As a shop associate, I want to record preparation, counter collection or cancellation so bookings and remaining stock stay accurate.\n\nDepends on FS-06 for the worklist and detail screen.",
      "acceptance_criteria": [
        "Staff can move Reserved to Ready, and Ready to Collected after confirming counter payment. Staff can cancel Reserved or Ready with a reason. Both Cancelled and Collected are final.",
        "A cancellation restores the full reservation quantity once if staff choose to put it back in stock. Choosing to discard the stock leaves availability unchanged. Collection leaves availability unchanged.",
        "Each successful change records the actor, time, previous status, resulting status and any cancellation reason and stock choice. If two staff members act on the same reservation at once, only one change from the same starting status succeeds. The other sees the current status and can refresh."
      ],
      "tasks": [
        {
          "summary": "Store audited fulfilment transitions atomically",
          "description": "Persist the audit history. Make the expected-status transition, any conditional stock return and the history insert atomic, including when reserving or adjusting the same stock at the same time.",
          "workstream": "database",
          "requirement_ids": [
            "FR-08",
            "FR-10"
          ],
          "acceptance_criteria": [
            "Two updates from the same prior status can apply only once. Cancelling with return-to-stock restores the quantity and records the transition in the same commit."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Reservation transition and stock concurrency test results",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Enforce fulfilment, payment and cancellation rules",
          "description": "Add protected state changes that enforce legal transitions, expected prior status, required counter-payment acknowledgement and cancellation reason and stock choice. Return current status on conflict. Keep contact data out of audit fields and operational logs.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-08",
            "NFR-02",
            "CON-01"
          ],
          "acceptance_criteria": [
            "Collection requires the Ready status and a counter-payment acknowledgement. Cancellation requires a reason and stock choice. Terminal orders reject later changes."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Transition API results for allowed, rejected and racing requests",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build staff fulfilment and cancellation controls",
          "description": "Show valid actions, a collect-after-payment acknowledgement and a cancel form with an explicit return-or-discard choice. Present the audit history and refresh state after a conflict.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-08",
            "NFR-01"
          ],
          "acceptance_criteria": [
            "Staff can mark a reservation ready or collected and cancel with a reason and stock choice. If a concurrent change wins, the UI offers to show the latest state."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Staff browser checks for status changes and a conflict",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Update stock and bouquet visibility",
      "description": "As a shop associate, I want to record stock changes and hide bouquets as needed so the public storefront matches what we can sell.\n\nDepends on FS-01 for bouquet records, FS-03 for reservation stock rules and FS-05 for staff access.",
      "acceptance_criteria": [
        "Staff can add or subtract available units with a reason. A change that would produce negative stock is refused. Each successful adjustment stores the staff actor, time, reason and resulting available quantity.",
        "Hiding a bouquet removes it from public list and detail reads and stops new reservations immediately. Existing reservations remain in the worklist, can be fulfilled or cancelled and keep the original price. Publishing makes the bouquet visible again with its current availability.",
        "Simultaneous stock movement and reservations leave a non-negative balance equal to the starting balance plus committed stock movements minus committed orders. Staff can see whether their adjustment succeeded after a network retry."
      ],
      "tasks": [
        {
          "summary": "Record inventory adjustments and audit history",
          "description": "Add audited stock movements with unique request keys. Apply each signed stock movement and its history in one transaction that locks or conditionally updates the same bouquet stock used by reservations.",
          "workstream": "database",
          "requirement_ids": [
            "FR-09",
            "FR-10"
          ],
          "acceptance_criteria": [
            "A stock adjustment changes availability and creates one audit record with actor, time, reason and resulting quantity. A repeated key or negative result cannot apply twice."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Stock adjustment transaction and replay results",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Add staff catalog and stock operations",
          "description": "Add protected staff catalog, stock adjustment and publish-state operations. Validate a nonzero integer adjustment and reason, replay successful stock requests safely, and record publish-state changes with the authenticated actor. Ensure publication and stock changes take effect on the next public read.",
          "workstream": "backend",
          "requirement_ids": [
            "FR-02",
            "FR-09",
            "NFR-02"
          ],
          "acceptance_criteria": [
            "A staff publish change takes effect on the next public read. Hidden bouquets cannot receive new reservations, and existing orders retain their original price."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Staff and public API results after hide and republish",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Build staff stock and publish controls",
          "description": "Build the staff catalog and stock view with current availability, adjustment and reason inputs, retry feedback and publish controls. Display the returned state after each update.",
          "workstream": "frontend",
          "requirement_ids": [
            "FR-09",
            "NFR-01"
          ],
          "acceptance_criteria": [
            "A staff user can add or remove available units with a reason, see the updated balance and hide or publish a bouquet. Refused changes get readable feedback."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Staff stock management walkthrough",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Deploy a recoverable and private service",
      "description": "As the engineer on support, I want repeatable deployment, operational signals and a tested recovery procedure so the shop can keep running.\n\nDepends on FS-03 for reservation data and FS-05 for staff identity. Staging setup can start before those stories. Production verification also uses the worklist to confirm privacy behavior.",
      "acceptance_criteria": [
        "Staging and production run over HTTPS with separate databases, secrets and staff identity configuration. Health checks distinguish an unavailable database from a healthy application. Failed reservations and server errors raise an alert without including customer contact data.",
        "Daily production database backups are enabled. The team restores a backup to an isolated environment and verifies a known booking, its inventory balance and its audit history. Staging proves that the previous app build still runs after the release migrations.",
        "Daily retention removes guest name, phone and the associated replay credentials and fingerprint from reservations at least 90 days past their pickup-window end. The staff record keeps the reference, status and operational totals. On restore, the retention job runs before the environment is used."
      ],
      "tasks": [
        {
          "summary": "Make guest contact and replay data purgeable",
          "description": "Make customer contact and replay fields purgeable. Add a repeatable cleanup operation that updates eligible rows without changing reservation totals, stock, reservation references or history.",
          "workstream": "database",
          "requirement_ids": [
            "NFR-02"
          ],
          "acceptance_criteria": [
            "Cleanup at 90 days past pickup removes guest contact and replay data while retaining the reference, totals, status and stock history. Running twice is safe."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Retention boundary and repeat-run database results",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Expose service health and contact-safe monitoring",
          "description": "Add liveness and database readiness checks, structured error and reservation-failure metrics, contact-data redaction and a safe entry point for scheduled cleanup.",
          "workstream": "backend",
          "requirement_ids": [
            "NFR-02",
            "NFR-03"
          ],
          "acceptance_criteria": [
            "Database unavailability marks readiness unhealthy. Reservation errors emit operational signals with no guest contact, and the scheduled entry point can run cleanup."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Database outage and log redaction checks",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Configure separate, recoverable environments",
          "description": "Prepare isolated HTTPS environments and migration steps, configure managed secrets, set failure alerts and schedule backups and retention. Record the last successful deployment, rollback commands and isolated restore procedure including retention before use.",
          "workstream": "deployment",
          "requirement_ids": [
            "NFR-02",
            "NFR-03"
          ],
          "acceptance_criteria": [
            "Both environments serve HTTPS with separate database and identity secrets. Production has scheduled backups and retention, and the release runbook records alert, restore and rollback procedures."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Environment configuration, schedule and recovery runbook review",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Rehearse alerting, database restore and app rollback",
          "description": "Rehearse failing database health, alerts, isolated restore and app rollback on staging. Check retention just before and at 90 days and verify that restored operational records remain usable after cleanup.",
          "workstream": "testing",
          "requirement_ids": [
            "NFR-02",
            "NFR-03"
          ],
          "acceptance_criteria": [
            "A rehearsal triggers an alert, restores a known reservation and stock balance into isolation, runs retention before use and proves the previous application build still serves after the migration."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Dated staging recovery and alert rehearsal record",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "Accept and launch the pickup service",
      "description": "As the shop owner, I want to trial a real pickup against the launch catalog so I can decide whether to open the service to customers.\n\nDepends on FS-01 through FS-09 and the owner’s final catalog, store information, hours, holiday closures, account list and counted opening stock.",
      "acceptance_criteria": [
        "Staging evidence records passing guest booking and staff collection, cancelled-and-restocked and cancelled-without-restock journeys. The tests also cover a sold-out race, a dropped response, a stale window and an unauthorized staff request.",
        "The owner completes a keyboard-accessible booking on a narrow viewport and a staff collection and cancellation on staging, verifies the shop information and reconfirms opening stock. Both the owner and release engineer record approval on the release story.",
        "After production deploy, the release engineer verifies health, public catalog, a staff sign-in and one controlled reservation followed by staff cancellation and stock restoration. The owner opens the storefront after smoke checks pass."
      ],
      "tasks": [
        {
          "summary": "Run the guest and staff release journeys",
          "description": "Run the release journey matrix against staging with seeded stock and an invited staff account. Attach the browser and API results, inventory deltas and keyboard and narrow-screen observations to the story.",
          "workstream": "testing",
          "requirement_ids": [
            "NFR-01",
            "NFR-04",
            "AC-01",
            "AC-02"
          ],
          "acceptance_criteria": [
            "Staging evidence shows successful booking and collection, both cancellation stock decisions, concurrent claims, a lost-response retry, a stale slot and unauthorized staff access."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Staging journey matrix, stock deltas and keyboard observations",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Verify owner acceptance with the launch catalog",
          "description": "Walk the owner through acceptance using the final catalog, address, hours and staff workflow. Record acceptance, the opening-stock tally and who approved the release.",
          "workstream": "testing",
          "requirement_ids": [
            "NFR-01",
            "NFR-04",
            "AC-01"
          ],
          "acceptance_criteria": [
            "The owner completes a keyboard booking and staff collection and cancellation on staging, verifies opening stock and store information, and signs the release with the release engineer."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Owner acceptance and opening stock tally attached to the release story",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        },
        {
          "summary": "Deploy and smoke-test the pickup service",
          "description": "Deploy the approved build, load the approved catalog and counted stock, smoke-test through reservation and cancellation, and record the production build and restored test quantity before opening the storefront.",
          "workstream": "deployment",
          "requirement_ids": [
            "NFR-03",
            "NFR-04"
          ],
          "acceptance_criteria": [
            "The production catalog and staff sign-in work. A controlled booking and cancellation restore the same available quantity before the public link is opened."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "Production build record and reservation smoke-test evidence",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    }
  ],
  "planning_notes": [
    "Start storefront catalog and staff authentication in parallel. Product content and the store calendar come from the shop owner.",
    "The reservation and receipt stories depend on authoritative pricing, stock and pickup rules. The worklist depends on stored reservations and staff authorization.",
    "Use the same available quantity for bookings, cancellation restocks and manual adjustments. The shop publishes only after owner acceptance and production smoke checks.",
    "If launch encounters a booking, stock or access failure, suspend public bookings, use the rehearsed rollback and reconcile existing reservations and stock before reopening."
  ]
}
```
