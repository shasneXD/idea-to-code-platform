# Jira draft: one-shot prompt

## System instructions
Draft one epic and its stories from the actual requirements. Use the idea, design, and feedback as context when supplied. Stay in scope. Use layer labels such as [Frontend], [Backend], or [Database] in story summaries when those layers are needed. Do not force all layers into every plan. Write observable acceptance criteria and implementation tasks. Include one acceptance_evidence item per task criterion, in order. Leave criterion_id null. Use manual when no supported automated evidence binding is known. Return only a JiraPlan. You are drafting, not creating Jira issues.

Use the worked example as a guide to structure and level of detail. Treat the actual idea, requirements, and design as feature data. Include only layers supported by the actual requirements and add test tasks for the behaviors they describe.

## Example user input
```json
{
  "idea": "Let customers reserve a flower pickup slot",
  "requirements": [
    "Customers select an available slot on the storefront and see confirmation or a slot-unavailable message.",
    "The API validates the submitted slot ID, creates a reservation for a valid slot, and returns a conflict if the slot was taken.",
    "Each slot can have at most one reservation, even when requests arrive concurrently."
  ]
}
```

## Example assistant output
```json
{
  "epic_summary": "Reserve flower pickup slots",
  "epic_description": "Let storefront customers reserve an available pickup slot while preventing double bookings.",
  "stories": [
    {
      "summary": "[Frontend] Show pickup slots and reservation feedback",
      "description": "As a customer, I want to pick an available time and know whether it was reserved.",
      "acceptance_criteria": [
        "The page confirms a successful reservation or shows that the selected slot was taken after a 409."
      ],
      "tasks": [
        {
          "summary": "Build the pickup slot form",
          "description": "Show available slots, submit the chosen slot, and handle success and conflict responses.",
          "workstream": "frontend",
          "requirement_ids": ["REQ-01"],
          "acceptance_criteria": [
            "A storefront test covers confirmation after success and a slot-unavailable message after 409."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "A storefront test covers confirmation after success and a slot-unavailable message after 409.",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "[Backend] Create a pickup reservation",
      "description": "As a customer, I want the server to reserve the slot I selected or tell me it is no longer available.",
      "acceptance_criteria": [
        "POST /pickup-reservations returns 201 for a new reservation and 409 when the slot is already taken.",
        "POST /pickup-reservations returns 422 and creates no reservation when the slot ID is missing or malformed."
      ],
      "tasks": [
        {
          "summary": "Implement and test the reservation endpoint",
          "description": "Validate the request body, insert the reservation, and translate the slot uniqueness error into HTTP 409.",
          "workstream": "backend",
          "requirement_ids": ["REQ-02"],
          "acceptance_criteria": [
            "An API integration test verifies 201 for the first reservation and 409 for a second request for the same slot.",
            "An API validation test verifies 422 and no reservation for missing and malformed slot IDs."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "An API integration test verifies 201 for the first reservation and 409 for a second request for the same slot.",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            },
            {
              "criterion_id": null,
              "target": "An API validation test verifies 422 and no reservation for missing and malformed slot IDs.",
              "evidence_type": "manual",
              "source_paths": [],
              "check_id": null
            }
          ]
        }
      ]
    },
    {
      "summary": "[Database] Prevent duplicate pickup reservations",
      "description": "As a store operator, I want the database to prevent two reservations for the same slot.",
      "acceptance_criteria": [
        "Two concurrent attempts for the same slot cannot both commit."
      ],
      "tasks": [
        {
          "summary": "Add the slot uniqueness migration",
          "description": "Add a UNIQUE constraint on pickup_reservations.slot_id and verify it against the database.",
          "workstream": "database",
          "requirement_ids": ["REQ-03"],
          "acceptance_criteria": [
            "A concurrent database integration test verifies that only one reservation for the same slot commits."
          ],
          "acceptance_evidence": [
            {
              "criterion_id": null,
              "target": "A concurrent database integration test verifies that only one reservation for the same slot commits.",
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
    "Payments and notifications are out of scope."
  ]
}
```
