// main releases; next publishes betas of the coming major (vX.0.0-beta.N).
const prerelease = process.env.GITHUB_REF_NAME === "next";

// Betas skip the CHANGELOG commit.
const WRITES_TO_BRANCH = new Set(["@semantic-release/changelog", "@semantic-release/git"]);

const plugins = [
  [
    "@semantic-release/commit-analyzer",
    {
      "preset": "conventionalcommits",
      "releaseRules": [
        {
          "breaking": true,
          "release": "major"
        },
        {
          "revert": true,
          "release": "patch"
        },
        {
          "type": "feat",
          "release": "minor"
        },
        {
          "type": "fix",
          "release": "patch"
        },
        {
          "type": "perf",
          "release": "patch"
        },
        {
          "type": "revert",
          "release": "patch"
        },
        {
          "type": "refactor",
          "release": "patch"
        },
        {
          "type": "docs",
          "release": false
        },
        {
          "type": "style",
          "release": false
        },
        {
          "type": "chore",
          "release": false
        },
        {
          "type": "test",
          "release": false
        },
        {
          "type": "build",
          "release": false
        },
        {
          "type": "ci",
          "release": false
        }
      ]
    }
  ],
  [
    "@semantic-release/release-notes-generator",
    {
      "preset": "conventionalcommits",
      "presetConfig": {
        "types": [
          {
            "type": "feat",
            "section": "Features"
          },
          {
            "type": "fix",
            "section": "Bug Fixes"
          },
          {
            "type": "perf",
            "section": "Performance Improvements"
          },
          {
            "type": "revert",
            "section": "Reverts"
          },
          {
            "type": "refactor",
            "section": "Code Refactoring",
            "effect": "bump"
          },
          {
            "type": "docs",
            "section": "Documentation",
            "effect": "hidden"
          },
          {
            "type": "style",
            "section": "Styles",
            "effect": "hidden"
          },
          {
            "type": "chore",
            "section": "Maintenance",
            "effect": "changelog"
          },
          {
            "type": "test",
            "section": "Tests",
            "effect": "hidden"
          },
          {
            "type": "build",
            "section": "Build System",
            "effect": "hidden"
          },
          {
            "type": "ci",
            "section": "CI/CD",
            "effect": "hidden"
          }
        ]
      }
    }
  ],
  [
    "@semantic-release/changelog",
    {
      "changelogFile": "CHANGELOG.md",
      "changelogTitle": "# Changelog\n\nAll notable changes to this project will be documented in this file. See [Conventional Commits](https://conventionalcommits.org) for commit guidelines."
    }
  ],
  [
    "@semantic-release/git",
    {
      "assets": [
        "CHANGELOG.md"
      ],
      "message": "chore(release): ${nextRelease.version} [skip ci]\n\n${nextRelease.notes}"
    }
  ],
  [
    "@semantic-release/github",
    {
      "releaseBodyTemplate": "<%= nextRelease.notes %>\n\n## Container Image\n\nPull this release:\n```bash\ndocker pull ghcr.io/mrgeetv/live-webcam-aggregator:v<%= nextRelease.version %>\n```\n\n[View all tags on GitHub Container Registry](https://github.com/mrgeetv/live-webcam-aggregator/pkgs/container/live-webcam-aggregator)"
    }
  ]
];

module.exports = {
  branches: ["main", { name: "next", prerelease: "beta" }],
  plugins: prerelease ? plugins.filter(([name]) => !WRITES_TO_BRANCH.has(name)) : plugins,
};
