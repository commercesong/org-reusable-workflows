"""Regression tests for mutable commit tags and mixed deployments."""
import os
import unittest
from unittest.mock import patch

import activate


@patch.dict(os.environ, AWS_REGION="us-east-1", AWS_ACCOUNT_ID="123456789012")
class DeploymentTests(unittest.TestCase):
    repo = "123456789012.dkr.ecr.us-east-1.amazonaws.com/service"

    def setUp(self):
        self.tags = {"commit": "new", "active": "old"}
        self.functions = {"primary": "new", "operator": "new"}
        self.state = {"resources": [{
            "mode": "managed", "type": "aws_lambda_function",
            "instances": [{"attributes": {"function_name": name, "arn": name,
                                          "image_uri": self.repo + ":commit"}}
                          for name in self.functions]
        }]}
        self.writes = []

    def aws(self, service, command, *args):
        if (service, command) == ("lambda", "get-function"):
            return {"Configuration": {"LastUpdateStatus": "Successful"},
                    "Code": {"ResolvedImageUri": self.repo + "@" + self.functions[args[-1]]}}
        if (service, command) == ("ecr", "batch-get-image"):
            digest = self.tags[args[-1].split("=")[1]]
            return {"images": [{"imageId": {"imageDigest": digest}, "imageManifest": "manifest"}],
                    "failures": []}
        self.assertEqual((service, command), ("ecr", "put-image"))
        self.writes.append(args)
        self.tags[args[3]] = args[5]

    def run_deploy(self):
        with patch.object(activate, "aws", self.aws):
            activate.activate(self.state, "service", "commit")

    def test_same_commit_rebuilt_while_one_function_still_runs_old_image(self):
        self.functions["operator"] = "old"
        with self.assertRaisesRegex(SystemExit, "operator"):
            self.run_deploy()
        self.assertEqual(self.writes, [])

    def test_exact_manifest_is_promoted_once(self):
        self.run_deploy()
        self.run_deploy()
        self.assertEqual(self.writes, [("--repository-name", "service", "--image-tag", "active",
                                        "--image-digest", "new", "--image-manifest", "manifest")])

    def test_missing_workload_blocks_tagging(self):
        self.state["resources"] = []
        with self.assertRaisesRegex(SystemExit, "No image deployment"):
            self.run_deploy()
        self.assertEqual(self.writes, [])

    def test_batch_submitter_uses_latest_active_revision_by_name(self):
        state = {"resources": [{
            "mode": "managed", "type": "aws_batch_job_definition",
            "instances": [{"attributes": {"name": "analysis", "arn": "analysis:2"}}]
        }]}
        jobs = [{"revision": rev, "jobDefinitionArn": f"analysis:{rev}",
                 "containerProperties": {"image": self.repo + ":commit"}} for rev in (2, 1)]
        with patch.object(activate, "aws", return_value={"jobDefinitions": jobs}) as describe:
            activate.verify(state, self.repo, "commit", "new")
            describe.assert_called_once_with("batch", "describe-job-definitions",
                                             "--job-definition-name", "analysis", "--status", "ACTIVE")
            jobs.append({"revision": 3, "jobDefinitionArn": "analysis:3"})
            with self.assertRaisesRegex(SystemExit, "different revision"):
                activate.verify(state, self.repo, "commit", "new")

    def test_commit_moved_during_verification_blocks_all_tagging(self):
        for manual in ("true", "false"):
            for active in ("new", "old"):
                with self.subTest(manual=manual, active=active), patch.dict(os.environ, MANUAL_DEPLOY=manual):
                    self.tags.update(commit="new", active=active)
                    with patch.object(activate, "verify", side_effect=lambda *_: self.tags.update(commit="rebuilt")):
                        with self.assertRaisesRegex(SystemExit, "Commit tag moved"):
                            self.run_deploy()
                    self.assertEqual(self.writes, [])
