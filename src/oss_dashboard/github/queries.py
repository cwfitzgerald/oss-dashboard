"""The GraphQL documents a refresh sends.

Every query asks for `rateLimit` so the client always has a fresh reading to put
in the progress stream; GraphQL offers no conditional requests, so watermarks
are the only economy available and each query is written to stop early against
one.

Issues and pull requests take different timeline enums and different state
enums, so the two shapes are spelled out separately rather than parameterised.
"""

from __future__ import annotations

__all__ = [
    "FORCE_PUSHES",
    "FORCE_PUSH_ITEM_TYPES",
    "FORCE_PUSH_PAGE_SIZE",
    "ISSUE_TIMELINE_ITEM_TYPES",
    "PULL_REQUEST_BATCH_ITEM_TYPES",
    "PULL_REQUEST_TIMELINE_ITEM_TYPES",
    "REPOSITORY_EXISTS",
    "REPO_ISSUES",
    "REPO_PULL_REQUESTS",
    "RESOLVE_ITEM",
    "SEARCH_ISSUES",
    "SEARCH_REVIEW_REQUESTED_IN_REPO",
    "TIMELINE_ISSUES",
    "TIMELINE_PAGE_SIZE",
    "TIMELINE_PULL_REQUESTS",
    "VIEWER",
]

#: Timeline entries one item's connection asks for per page. `NODES_BATCH_SIZE`
#: items share the main document, so this multiplies into the entries it asks
#: for: 1000, inside the 2000 a document that selects no force pushes was
#: measured whole over. Raising this without moving that bound reintroduces
#: mid-timeline truncation; see `refresh.NODES_BATCH_SIZE`.
TIMELINE_PAGE_SIZE = 100

#: Force pushes one page of the companion document carries. That document
#: selects force pushes, so the narrow bracket bounds it — whole at 334 asked
#: entries, short from 373 — and a whole batch of these pages is 250, inside it.
#: See `refresh.NODES_BATCH_SIZE`.
FORCE_PUSH_PAGE_SIZE = 25

#: What the companion document asks for, alone.
FORCE_PUSH_ITEM_TYPES = ("HEAD_REF_FORCE_PUSHED_EVENT",)

#: `resetAt` rides along so the top bar can say when the budget comes back, and
#: can return to the full limit on its own once that instant has passed.
_RATE_LIMIT = "rateLimit { remaining limit resetAt }"

_REPOSITORY = "repository { name owner { login } }"

_REVIEWER = """
          __typename
          ... on User { login }
          ... on Team { combinedSlug }
"""

_PULL_REQUEST_FIELDS = f"""
    __typename
    id
    number
    title
    url
    state
    isDraft
    createdAt
    updatedAt
    closedAt
    mergedAt
    author {{ __typename login }}
    {_REPOSITORY}
    assignees(first: 10) {{ nodes {{ login }} }}
    reviewDecision
    reviewRequests(first: 10) {{
      nodes {{ requestedReviewer {{ {_REVIEWER} }} }}
    }}
"""

_ISSUE_FIELDS = f"""
    __typename
    id
    number
    title
    url
    state
    createdAt
    updatedAt
    closedAt
    author {{ __typename login }}
    {_REPOSITORY}
    assignees(first: 10) {{ nodes {{ login }} }}
"""

#: Everything a pull request's timeline is read for. No document asks for all of
#: it: the two below split it between them and the reader folds them back
#: together, so this is the completeness statement they are checked against.
#: `totalCount` on a filtered timeline connection ignores the filters, so
#: pagination follows `pageInfo` and nothing else.
PULL_REQUEST_TIMELINE_ITEM_TYPES = (
    "ISSUE_COMMENT",
    "PULL_REQUEST_REVIEW",
    "PULL_REQUEST_COMMIT",
    "REVIEW_REQUESTED_EVENT",
    "REVIEW_REQUEST_REMOVED_EVENT",
    "ASSIGNED_EVENT",
    "UNASSIGNED_EVENT",
    "MENTIONED_EVENT",
    "HEAD_REF_FORCE_PUSHED_EVENT",
    "CLOSED_EVENT",
    "MERGED_EVENT",
    "REOPENED_EVENT",
)

#: What the main document asks for: the same, less force pushes. Asking for
#: those alongside anything else costs a many-node document entries it does not
#: admit to dropping. See `refresh.NODES_BATCH_SIZE`.
PULL_REQUEST_BATCH_ITEM_TYPES = tuple(
    kind
    for kind in PULL_REQUEST_TIMELINE_ITEM_TYPES
    if kind not in FORCE_PUSH_ITEM_TYPES
)

ISSUE_TIMELINE_ITEM_TYPES = (
    "ISSUE_COMMENT",
    "ASSIGNED_EVENT",
    "UNASSIGNED_EVENT",
    "MENTIONED_EVENT",
    "CLOSED_EVENT",
    "REOPENED_EVENT",
)

_PULL_REQUEST_BATCH_TIMELINE_NODE = f"""
        __typename
        ... on IssueComment {{ id createdAt author {{ login }} }}
        ... on PullRequestReview {{
          id createdAt submittedAt state author {{ login }}
        }}
        ... on PullRequestCommit {{
          id commit {{
            oid
            committedDate
            author {{ user {{ login }} }}
            committer {{ user {{ login }} }}
          }}
        }}
        ... on ReviewRequestedEvent {{
          id createdAt actor {{ login }}
          requestedReviewer {{ {_REVIEWER} }}
        }}
        ... on ReviewRequestRemovedEvent {{
          id createdAt actor {{ login }}
          requestedReviewer {{ {_REVIEWER} }}
        }}
        ... on AssignedEvent {{
          id createdAt actor {{ login }}
          assignee {{ __typename ... on User {{ login }} }}
        }}
        ... on UnassignedEvent {{
          id createdAt actor {{ login }}
          assignee {{ __typename ... on User {{ login }} }}
        }}
        ... on MentionedEvent {{ id createdAt actor {{ login }} }}
        ... on ClosedEvent {{ id createdAt actor {{ login }} }}
        ... on MergedEvent {{ id createdAt actor {{ login }} }}
        ... on ReopenedEvent {{ id createdAt actor {{ login }} }}
"""

#: The force-push fragment goes with the force-push item type: a document that
#: cannot return one has no use for it, and only the companion can.
_FORCE_PUSH_ONLY_NODE = """
        __typename
        ... on HeadRefForcePushedEvent { id createdAt actor { login } }
"""

_ISSUE_TIMELINE_NODE = """
        __typename
        ... on IssueComment { id createdAt author { login } }
        ... on AssignedEvent {
          id createdAt actor { login }
          assignee { __typename ... on User { login } }
        }
        ... on UnassignedEvent {
          id createdAt actor { login }
          assignee { __typename ... on User { login } }
        }
        ... on MentionedEvent { id createdAt actor { login } }
        ... on ClosedEvent { id createdAt actor { login } }
        ... on ReopenedEvent { id createdAt actor { login } }
"""


VIEWER = f"""
query {{
  {_RATE_LIMIT}
  viewer {{ login }}
}}
"""


REPO_PULL_REQUESTS = f"""
query($owner: String!, $name: String!, $states: [PullRequestState!], $cursor: String) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    pullRequests(
      first: 50
      states: $states
      orderBy: {{field: UPDATED_AT, direction: DESC}}
      after: $cursor
    ) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_PULL_REQUEST_FIELDS} }}
    }}
  }}
}}
"""


REPO_ISSUES = f"""
query($owner: String!, $name: String!, $states: [IssueState!], $cursor: String) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    issues(
      first: 50
      states: $states
      orderBy: {{field: UPDATED_AT, direction: DESC}}
      after: $cursor
    ) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_ISSUE_FIELDS} }}
    }}
  }}
}}
"""


SEARCH_ISSUES = f"""
query($q: String!, $cursor: String) {{
  {_RATE_LIMIT}
  search(query: $q, type: ISSUE, first: 50, after: $cursor) {{
    issueCount
    pageInfo {{ hasNextPage endCursor }}
    nodes {{
      __typename
      ... on Issue {{ {_ISSUE_FIELDS} }}
      ... on PullRequest {{ {_PULL_REQUEST_FIELDS} }}
    }}
  }}
}}
"""


#: One narrow question, asked of one repository: are any of its pull requests
#: waiting on a review from me? `review-requested:@me` resolves team membership
#: on GitHub's side, which is the only way to tell whether a request naming a
#: team is one aimed at me. Small on purpose — it is asked while somebody waits
#: for an item they just added to appear. The caller matches on node id, so the
#: node id is all it asks for.
SEARCH_REVIEW_REQUESTED_IN_REPO = f"""
query($q: String!) {{
  {_RATE_LIMIT}
  search(query: $q, type: ISSUE, first: 25) {{
    nodes {{
      __typename
      ... on PullRequest {{ id }}
    }}
  }}
}}
"""


#: Does this repository exist, and what does GitHub call it? Asked once when a
#: repository is added, and nothing else: no issues, no pull requests, no
#: import. `nameWithOwner` comes back so the settings screen can store the
#: capitalisation GitHub uses rather than the one that was typed.
REPOSITORY_EXISTS = f"""
query($owner: String!, $name: String!) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{ id nameWithOwner }}
}}
"""


RESOLVE_ITEM = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    issueOrPullRequest(number: $number) {{
      __typename
      ... on Issue {{ {_ISSUE_FIELDS} }}
      ... on PullRequest {{ {_PULL_REQUEST_FIELDS} }}
    }}
  }}
}}
"""


#: The main half of one or more pull requests' timelines, asked for by node id.
#: Everything but the force pushes, which `FORCE_PUSHES` asks for separately;
#: `refresh.NODES_BATCH_SIZE` says why they cannot ride along. One id or ten,
#: this is the document — the filter a cursor was minted under is the filter it
#: has to be spent under, and one document for every arity is what makes that
#: true without a rule to remember.
TIMELINE_PULL_REQUESTS = f"""
query($ids: [ID!]!, $since: DateTime, $cursor: String) {{
  {_RATE_LIMIT}
  nodes(ids: $ids) {{
    __typename
    ... on PullRequest {{
      {_PULL_REQUEST_FIELDS}
      timelineItems(
        first: {TIMELINE_PAGE_SIZE}
        since: $since
        after: $cursor
        itemTypes: [{", ".join(PULL_REQUEST_BATCH_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_PULL_REQUEST_BATCH_TIMELINE_NODE} }}
      }}
    }}
  }}
}}
"""


#: The other half: the force pushes of the same pull requests, over the same
#: window, asked for by themselves. Read for every id `TIMELINE_PULL_REQUESTS`
#: was asked for, and folded into the same timeline before anything reads it, so
#: what is recorded does not depend on which document carried what.
#:
#: `id` comes back because the answer is matched to the item by node id; the
#: item's own fields came with the main half and are not asked for twice.
FORCE_PUSHES = f"""
query($ids: [ID!]!, $since: DateTime, $cursor: String) {{
  {_RATE_LIMIT}
  nodes(ids: $ids) {{
    __typename
    ... on PullRequest {{
      id
      timelineItems(
        first: {FORCE_PUSH_PAGE_SIZE}
        since: $since
        after: $cursor
        itemTypes: [{", ".join(FORCE_PUSH_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_FORCE_PUSH_ONLY_NODE} }}
      }}
    }}
  }}
}}
"""


TIMELINE_ISSUES = f"""
query($ids: [ID!]!, $since: DateTime, $cursor: String) {{
  {_RATE_LIMIT}
  nodes(ids: $ids) {{
    __typename
    ... on Issue {{
      {_ISSUE_FIELDS}
      timelineItems(
        first: {TIMELINE_PAGE_SIZE}
        since: $since
        after: $cursor
        itemTypes: [{", ".join(ISSUE_TIMELINE_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_ISSUE_TIMELINE_NODE} }}
      }}
    }}
  }}
}}
"""
