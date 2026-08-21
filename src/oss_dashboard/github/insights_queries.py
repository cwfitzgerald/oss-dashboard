"""The GraphQL documents an insights refresh sends.

Insights asks different questions of the same API than the dashboard does: every
pull request in one repository rather than the ones that involve me, and each
one's whole timeline rather than the window since a watermark. The documents are
therefore their own, and the fragments are copied rather than shared, so a
change made for the dashboard cannot silently change what this page reads.

Every query asks for `rateLimit`, so the client always holds a fresh reading for
the progress stream. Every query is named, because several of them select the
same field of the same object under different filters and a name is what tells
them apart in a log or a trace.
"""

from __future__ import annotations

__all__ = [
    "COLLABORATOR_PERMISSION",
    "FORCE_PUSH_ITEM_TYPES",
    "FORCE_PUSH_PAGE_SIZE",
    "PR_BATCH_ITEM_TYPES",
    "PR_FORCE_PUSH_BATCH",
    "PR_FORCE_PUSH_PAGE",
    "PR_LIST_PAGE_SIZE",
    "PR_STATE_BATCH",
    "PR_STATE_PAGE",
    "PR_TIMELINE",
    "PR_TIMELINE_BATCH",
    "PR_TIMELINE_ITEM_TYPES",
    "REPO_PULL_REQUEST_PAGE",
    "REVIEW_COMMENT_PAGE",
    "REVIEW_COMMENT_PAGE_SIZE",
    "STATE_ITEM_TYPES",
    "STATE_PAGE_SIZE",
    "TIMELINE_PAGE_SIZE",
]

#: Pull requests one list page carries. The page walk is the cheap half of a
#: refresh; the timelines behind it are the expensive one.
PR_LIST_PAGE_SIZE = 50

#: Timeline entries one page of one pull request's timeline carries.
TIMELINE_PAGE_SIZE = 100

#: Force pushes one page of a force-push-only connection carries. Small because
#: a batched force-push document has a measured ceiling on the entries it may
#: ask for at all; see `insights.FORCE_PUSH_BATCH_SIZE`.
FORCE_PUSH_PAGE_SIZE = 25

#: State and assignment events one page of a repair's connection carries. Small
#: for the same reason: the ceiling counts the entries a document asks for, so a
#: batched document's page size is half of what bounds it. See
#: `insights.STATE_BATCH_SIZE`. A pull request drafted, reopened or reassigned
#: more than this many times is rare, and the rest of its events are paged.
STATE_PAGE_SIZE = 12

#: Review-thread comments read per page of one review's replies. A review
#: holding more than this is rare, but the reply past the page can be the
#: author's answer that hands the pull request back, so the rest is read too.
REVIEW_COMMENT_PAGE_SIZE = 100

#: `cost` rides along because points are not requests: GitHub bills a batched
#: document more than a list page, and the rate-limit floor has to reserve what
#: the requests in flight will really take.
_RATE_LIMIT = "rateLimit { remaining limit resetAt cost }"

_PULL_REQUEST_FIELDS = """
      number
      id
      title
      author { login }
      authorAssociation
      state
      isDraft
      createdAt
      updatedAt
      closedAt
      mergedAt
      assignees(first: 20) { nodes { login } }
"""

#: `totalCount` on a filtered timeline connection ignores the filters, so
#: pagination follows `pageInfo` and nothing else.
PR_TIMELINE_ITEM_TYPES = (
    "ISSUE_COMMENT",
    "PULL_REQUEST_REVIEW",
    "PULL_REQUEST_COMMIT",
    "HEAD_REF_FORCE_PUSHED_EVENT",
    "READY_FOR_REVIEW_EVENT",
    "CONVERT_TO_DRAFT_EVENT",
    "CLOSED_EVENT",
    "MERGED_EVENT",
    "REOPENED_EVENT",
    "ASSIGNED_EVENT",
    "UNASSIGNED_EVENT",
)

#: The same, less force pushes: asking a many-pull-request document for those
#: costs it entries of other types it does not admit to dropping. See
#: `insights.NODES_BATCH_SIZE`.
PR_BATCH_ITEM_TYPES = tuple(
    kind for kind in PR_TIMELINE_ITEM_TYPES if kind != "HEAD_REF_FORCE_PUSHED_EVENT"
)

#: What a force-push-only document asks for, alone.
FORCE_PUSH_ITEM_TYPES = ("HEAD_REF_FORCE_PUSHED_EVENT",)

#: The types a repair refetches: every type the truncation drops. The document
#: that predates the split selected the assignment types beside the state ones,
#: so both were droppable and both are read again.
STATE_ITEM_TYPES = (
    "READY_FOR_REVIEW_EVENT",
    "CONVERT_TO_DRAFT_EVENT",
    "MERGED_EVENT",
    "CLOSED_EVENT",
    "REOPENED_EVENT",
    "ASSIGNED_EVENT",
    "UNASSIGNED_EVENT",
)

_CONTENT_NODES = f"""
          ... on IssueComment {{
            id createdAt author {{ login }} authorAssociation
          }}
          ... on PullRequestReview {{
            id submittedAt state author {{ login }} authorAssociation
            comments(first: {REVIEW_COMMENT_PAGE_SIZE}) {{
              pageInfo {{ hasNextPage endCursor }}
              nodes {{ id createdAt author {{ login }} authorAssociation }}
            }}
          }}
          ... on PullRequestCommit {{
            id
            commit {{
              oid
              committedDate
              author {{ user {{ login }} }}
              committer {{ user {{ login }} }}
            }}
          }}
"""

_FORCE_PUSH_NODE = """
          ... on HeadRefForcePushedEvent { id createdAt actor { login } }
"""

_STATE_NODES = """
          ... on ReadyForReviewEvent { id createdAt actor { login } }
          ... on ConvertToDraftEvent { id createdAt actor { login } }
          ... on ClosedEvent { id createdAt actor { login } }
          ... on MergedEvent { id createdAt actor { login } }
          ... on ReopenedEvent { id createdAt actor { login } }
"""

_ASSIGNMENT_NODES = """
          ... on AssignedEvent {
            id createdAt actor { login }
            assignee { __typename ... on User { login } }
          }
          ... on UnassignedEvent {
            id createdAt actor { login }
            assignee { __typename ... on User { login } }
          }
"""

_TYPENAME = "\n          __typename"

_TIMELINE_NODE = (
    f"{_TYPENAME}{_CONTENT_NODES}{_FORCE_PUSH_NODE}{_STATE_NODES}"
    f"{_ASSIGNMENT_NODES}"
)

#: The batched document's selection. The force-push fragment goes with the
#: force-push item type: a document that cannot return one has no use for it.
_BATCH_TIMELINE_NODE = (
    f"{_TYPENAME}{_CONTENT_NODES}{_STATE_NODES}{_ASSIGNMENT_NODES}"
)

_FORCE_PUSH_ONLY_NODE = f"{_TYPENAME}{_FORCE_PUSH_NODE}"

_STATE_ONLY_NODE = f"{_TYPENAME}{_STATE_NODES}{_ASSIGNMENT_NODES}"


#: One page of every pull request in a repository, newest update first. No state
#: filter: a pull request closed since the last refresh has to be walked, and
#: the graph counts closed ones for every week they were open.
#:
#: `viewerPermission` rides along because it costs nothing here and answers the
#: one question that decides whether the collaborator lookups below can be asked
#: at all. It is read from the first page and ignored on the rest.
#:
#: `totalCount` is the every-pull-request total, which a backfill reports its
#: progress against. This connection carries no state filter, so the count is
#: the real one: GitHub answers `totalCount` on a *filtered* connection with the
#: unfiltered total, which is why nothing else here trusts one.
REPO_PULL_REQUEST_PAGE = f"""
query InsightsPullRequestPage($owner: String!, $name: String!, $cursor: String) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    viewerPermission
    pullRequests(
      orderBy: {{field: UPDATED_AT, direction: DESC}}
      first: {PR_LIST_PAGE_SIZE}
      after: $cursor
    ) {{
      totalCount
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_PULL_REQUEST_FIELDS} }}
    }}
  }}
}}
"""


#: One page of one pull request's timeline, from the beginning. This is what a
#: pull request `PR_TIMELINE_BATCH` could not answer for whole is read with.
#: Insights refetches
#: a whole timeline rather than windowing it: the store is a rebuildable cache, and
#: a full read is what lets a refetch correct what is there instead of appending to
#: it.
#:
#: One node, so this document keeps force pushes: the truncation
#: `insights.NODES_BATCH_SIZE` records is a many-node one, and a single fetch
#: answers whole every time it was measured.
PR_TIMELINE = f"""
query InsightsTimeline(
  $owner: String!, $name: String!, $number: Int!, $cursor: String
) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      timelineItems(
        first: {TIMELINE_PAGE_SIZE}
        after: $cursor
        itemTypes: [{", ".join(PR_TIMELINE_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_TIMELINE_NODE} }}
      }}
    }}
  }}
}}
"""


#: The first page of the timelines of many pull requests, asked for by node id.
#: This is what makes a backfill affordable: one query per `NODES_BATCH_SIZE`
#: pull requests rather than one per pull request. Read together with
#: `insights.NODES_BATCH_SIZE`, which records why this document asks for no
#: force pushes and `PR_FORCE_PUSH_BATCH` gets them instead.
#:
#: There is no cursor here. One connection cursor cannot page many nodes, so a
#: pull request whose timeline runs past this page is read again on its own with
#: `PR_TIMELINE`, from the beginning.
PR_TIMELINE_BATCH = f"""
query InsightsTimelineBatch($ids: [ID!]!) {{
  {_RATE_LIMIT}
  nodes(ids: $ids) {{
    __typename
    ... on PullRequest {{
      number
      timelineItems(
        first: {TIMELINE_PAGE_SIZE}
        itemTypes: [{", ".join(PR_BATCH_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_BATCH_TIMELINE_NODE} }}
      }}
    }}
  }}
}}
"""


#: The force pushes of many pull requests, asked for by node id and by
#: themselves. `insights.FORCE_PUSH_BATCH_SIZE` says why they cannot ride along
#: with the rest of a timeline and how large a batch may be.
PR_FORCE_PUSH_BATCH = f"""
query InsightsForcePushBatch($ids: [ID!]!) {{
  {_RATE_LIMIT}
  nodes(ids: $ids) {{
    __typename
    ... on PullRequest {{
      number
      timelineItems(
        first: {FORCE_PUSH_PAGE_SIZE}
        itemTypes: [{", ".join(FORCE_PUSH_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_FORCE_PUSH_ONLY_NODE} }}
      }}
    }}
  }}
}}
"""


#: The rest of one pull request's force pushes, where a batched page said there
#: were more. Rare: the most any repository has shown is a few dozen.
PR_FORCE_PUSH_PAGE = f"""
query InsightsForcePushPage(
  $owner: String!, $name: String!, $number: Int!, $cursor: String
) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      timelineItems(
        first: {FORCE_PUSH_PAGE_SIZE}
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


#: The draft, close, merge, reopen and assignment events of many pull requests.
#: What a repair reads to replace what an older press's batched document dropped;
#: see `insights.STATE_BATCH_SIZE`.
PR_STATE_BATCH = f"""
query InsightsStateBatch($ids: [ID!]!) {{
  {_RATE_LIMIT}
  nodes(ids: $ids) {{
    __typename
    ... on PullRequest {{
      number
      timelineItems(
        first: {STATE_PAGE_SIZE}
        itemTypes: [{", ".join(STATE_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_STATE_ONLY_NODE} }}
      }}
    }}
  }}
}}
"""


#: The rest of one pull request's repaired events, where a repair's batched page
#: said there were more.
PR_STATE_PAGE = f"""
query InsightsStatePage(
  $owner: String!, $name: String!, $number: Int!, $cursor: String
) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      timelineItems(
        first: {STATE_PAGE_SIZE}
        after: $cursor
        itemTypes: [{", ".join(STATE_ITEM_TYPES)}]
      ) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {_STATE_ONLY_NODE} }}
      }}
    }}
  }}
}}
"""


#: The rest of one review's thread comments, where a timeline page said there
#: were more. A nested connection cannot be paged from inside the timeline
#: document, so the review is asked for by id instead.
REVIEW_COMMENT_PAGE = f"""
query InsightsReviewComments($id: ID!, $cursor: String) {{
  {_RATE_LIMIT}
  node(id: $id) {{
    ... on PullRequestReview {{
      comments(first: {REVIEW_COMMENT_PAGE_SIZE}, after: $cursor) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ id createdAt author {{ login }} authorAssociation }}
      }}
    }}
  }}
}}
"""


#: What one login may do to one repository. Asked only where the token has push
#: access, because GitHub answers a `collaborators` connection with `FORBIDDEN`
#: otherwise. `query:` is a search over the collaborator list, so the answer is
#: matched back by login rather than trusted to hold one edge.
COLLABORATOR_PERMISSION = f"""
query InsightsCollaborator($owner: String!, $name: String!, $login: String!) {{
  {_RATE_LIMIT}
  repository(owner: $owner, name: $name) {{
    collaborators(query: $login, first: 5) {{
      edges {{ permission node {{ login }} }}
    }}
  }}
}}
"""
