// Enforces Conventional Commits (Angular preset), matching the commit types
// that python-semantic-release's `commit_parser = "conventional"` (see
// `[tool.semantic_release]` in pyproject.toml) actually understands:
// semantic_release.commit_parser.conventional.ConventionalCommitParserOptions.allowed_tags ==
// ('feat', 'fix', 'perf', 'build', 'chore', 'ci', 'docs', 'style', 'refactor', 'test')
//
// @commitlint/config-conventional additionally allows 'revert' by default,
// but python-semantic-release's angular parser does NOT include 'revert' in
// its allowed_tags — such a commit would be treated as non-conventional
// (ignored entirely, not even logged) rather than as a deliberate no-release
// commit like 'chore'/'docs'. The override below drops 'revert' so commitlint
// never green-lights a commit type the release tool silently discards.
// Dependabot writes "chore(deps): Bump x from 1 to 2" with a capital B, which the
// subject-case rule rejects; its commits are generated, so commitlint skips them.
export default {
  extends: ['@commitlint/config-conventional'],
  ignores: [(message) => message.includes('Signed-off-by: dependabot[bot]')],
  rules: {
    'type-enum': [
      2,
      'always',
      ['feat', 'fix', 'perf', 'build', 'chore', 'ci', 'docs', 'style', 'refactor', 'test'],
    ],
  },
};
