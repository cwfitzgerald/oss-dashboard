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
    "ISSUE_TIMELINE_ITEM_TYPES",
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

#: Timeline entries one item's connection asks for per page. Read together with
#: `refresh.NODES_BATCH_SIZE`: the product of the two is what one query can ask
#: GitHub to return, and that product is what has to stay inside a budget.
TIMELINE_PAGE_SIZE = 100

_RATE_LIMIT = "rateLimit { remaining limit resetAt cost }"

_REPOSITORY = "repository { name owner { login } }"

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
    author {{ login }}
    {_REPOSITORY}
    assignees(first: 10) {{ nodes {{ login }} }}
    reviewRequests(first: 10) {{
      nodes {{
        requestedReviewer {{
          __typename
          ... on User {{ login }}
          ... on Team {{ combinedSlug }}
        }}
      }}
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
    author {{ login }}
    {_REPOSITORY}
    assignees(first: 10) {{ nodes {{ login }} }}
"""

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

ISSUE_TIMELINE_ITEM_TYPES = (
    "ISSUE_COMMENT",
    "ASSIGNED_EVENT",
    "UNASSIGNED_EVENT",
    "MENTIONED_EVENT",
    "CLOSED_EVENT",
    "REOPENED_EVENT",
)

_REVIEWER = """
          __typename
          ... on User { login }
          ... on Team { combinedSlug }
"""

_PULL_REQUEST_TIMELINE_NODE = f"""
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
        ... on HeadRefForcePushedEvent {{ id createdAt actor {{ login }} }}
        ... on ClosedEvent {{ id createdAt actor {{ login }} }}
        ... on MergedEvent {{ id createdAt actor {{ login }} }}
        ... on ReopenedEvent {{ id createdAt actor {{ login }} }}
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
#: for an item they just added to appear.
SEARCH_REVIEW_REQUESTED_IN_REPO = f"""
query($q: String!) {{
  {_RATE_LIMIT}
  search(query: $q, type: ISSUE, first: 25) {{
    issueCount
    nodes {{
      __typename
      ... on PullRequest {{ id number }}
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
  repository(owner: $owner, name: $name) {{ id nameWithOwner isArchived }}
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
        itemTypes: [{", ".join(PULL_REQUEST_TIMELINE_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_PULL_REQUEST_TIMELINE_NODE} }}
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
