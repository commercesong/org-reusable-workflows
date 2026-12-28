"""Verify the applied deployment, then tag its exact manifest without rebuilding it."""
from datetime import datetime, timezone
import json
import os
import subprocess


def aws(*args):
    output = subprocess.check_output(["aws", *args, "--output", "json"])
    return json.loads(output) if output else None


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def verify(state, repo, tag, digest):
    """Use Terraform for resource identities only. Read the deployed images from AWS."""
    targets = 0
    expected = {repo + ":" + tag, repo + "@" + digest}

    def check_images(images):
        matches = [i for i in images if i.startswith((repo + ":", repo + "@"))]
        require(matches and all(i in expected for i in matches), "Unexpected deployment image")

    for resource in state["resources"]:
        if resource["mode"] != "managed":
            continue
        kind = resource["type"]
        for instance in resource["instances"]:
            a = instance["attributes"]
            if kind == "aws_lambda_function" and a.get("image_uri"):
                result = aws("lambda", "get-function", "--function-name", a["arn"])
                require(result["Configuration"]["LastUpdateStatus"] == "Successful"
                        and result["Code"]["ResolvedImageUri"] == repo + "@" + digest,
                        f"Lambda {a['function_name']} does not run the candidate digest")
            elif kind == "aws_batch_job_definition":
                # The submitter uses a name without a revision, so Batch picks the newest active one.
                jobs = aws("batch", "describe-job-definitions", "--job-definition-name",
                           a["name"], "--status", "ACTIVE")["jobDefinitions"]
                require(jobs, "No active Batch job definition")
                job = max(jobs, key=lambda item: item["revision"])
                require(job["jobDefinitionArn"] == a["arn"], "Batch uses a different revision")
                check_images([job["containerProperties"]["image"]])
            elif kind == "aws_ecs_task_definition":
                task = aws("ecs", "describe-task-definition", "--task-definition", a["arn"])["taskDefinition"]
                require(task["status"] == "ACTIVE", "Inactive ECS task definition")
                check_images([c["image"] for c in task["containerDefinitions"]])
            elif kind == "aws_cloudwatch_event_target" and a.get("ecs_target"):
                rule = aws("events", "list-targets-by-rule", "--rule", a["rule"],
                           "--event-bus-name", a["event_bus_name"])
                target, = [t for t in rule["Targets"] if t["Id"] == a["target_id"]]
                require(target["EcsParameters"]["TaskDefinitionArn"] == a["ecs_target"][0]["task_definition_arn"],
                        "EventBridge points to a different task definition")
                continue
            elif kind == "aws_scheduler_schedule" and a["target"][0].get("ecs_parameters"):
                schedule = aws("scheduler", "get-schedule", "--name", a["name"], "--group-name", a["group_name"])
                expected_task = a["target"][0]["ecs_parameters"][0]["task_definition_arn"]
                require(schedule["Target"]["EcsParameters"]["TaskDefinitionArn"] == expected_task,
                        "Scheduler points to a different task definition")
                continue
            elif kind == "aws_ecs_service":
                cluster, service = a["cluster"], a["name"]
                args = ["--cluster", cluster, "--services", service]
                aws("ecs", "wait", "services-stable", *args)
                live, = aws("ecs", "describe-services", *args)["services"]
                require(live["taskDefinition"] == a["task_definition"], "ECS deployment rolled back")
                tasks = aws("ecs", "list-tasks", "--cluster", cluster, "--service-name", service)["taskArns"]
                require(len(tasks) == live["desiredCount"], "ECS task count changed")
                for arn in tasks:
                    running, = aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", arn)["tasks"]
                    containers = [c for c in running["containers"] if c["image"] in expected]
                    require(containers and all(c.get("imageDigest") == digest for c in containers),
                            "Running ECS digest does not match")
                continue
            else:
                continue
            targets += 1
    require(targets, "No image deployment found in Terraform state")


def activate(state, name, tag):
    repo = f"{os.environ['AWS_ACCOUNT_ID']}.dkr.ecr.{os.environ['AWS_REGION']}.amazonaws.com/{name}"
    args = ["--repository-name", name]

    def lookup(label):
        return aws("ecr", "batch-get-image", *args, "--image-ids", "imageTag=" + label)

    def check_commit_tag():
        latest, = lookup(tag)["images"]
        require(latest["imageId"]["imageDigest"] == digest, "Commit tag moved during verification")

    candidate, = lookup(tag)["images"]
    digest = candidate["imageId"]["imageDigest"]
    verify(state, repo, tag, digest)
    if os.environ.get("MANUAL_DEPLOY") == "true":
        author = subprocess.check_output(["git", "log", "-1", "--format=%an"], text=True)
        check_commit_tag()
        for label in [datetime.now(timezone.utc).strftime("deployedon-%Y%m%d%H%M%S"),
                      "deployedby-" + author.strip().replace(" ", "-")]:
            if not any(i["imageId"]["imageDigest"] == digest for i in lookup(label)["images"]):
                aws("ecr", "put-image", *args, "--image-tag", label, "--image-digest", digest,
                    "--image-manifest", candidate["imageManifest"])
    current = lookup("active")
    check_commit_tag()
    if current["images"] and current["images"][0]["imageId"]["imageDigest"] == digest:
        return
    require(all(f["failureCode"] == "ImageNotFound" for f in current["failures"]), "Cannot read active tag")
    aws("ecr", "put-image", *args, "--image-tag", "active", "--image-digest", digest,
        "--image-manifest", candidate["imageManifest"])
    active, = lookup("active")["images"]
    require(active["imageId"]["imageDigest"] == digest, "Active tag verification failed")


if __name__ == "__main__":
    activate(json.loads(subprocess.check_output(["terraform", "state", "pull"])),
             os.environ["IMAGE_NAME"], os.environ["COMMIT_HASH"])
