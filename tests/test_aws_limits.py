"""AWS limits that ``terraform validate`` doesn't check.

A clean plan can still fail halfway through ``apply`` when AWS rejects a value the
provider accepted. Plan A's first apply did (1 Jan 2027): EC2 refused an apostrophe
in a security group description after 79 of 100 resources had been made.
"""

import re
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"

# EC2 accepts only these characters in security group and rule descriptions, up to 255.
SG_DESCRIPTION = re.compile(r"[a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]{0,255}")
SG_RESOURCES = {
    "aws_security_group",
    "aws_security_group_rule",
    "aws_vpc_security_group_ingress_rule",
    "aws_vpc_security_group_egress_rule",
}
BLOCK = re.compile(r'^resource "([a-z0-9_]+)" "([a-z0-9_]+)" \{(.*?)^\}', re.S | re.M)
DESCRIPTION = re.compile(r'^\s*description\s*=\s*"((?:[^"\\]|\\.)*)"', re.M)


def _security_group_descriptions():
    for tf in sorted(DEPLOY.rglob("*.tf")):
        if ".terraform" in tf.parts:
            continue
        for block in BLOCK.finditer(tf.read_text()):
            if block.group(1) in SG_RESOURCES:
                for text in DESCRIPTION.findall(block.group(3)):
                    yield f"{tf.relative_to(DEPLOY)} {block.group(1)}.{block.group(2)}", text


def test_security_group_descriptions_use_only_characters_ec2_accepts():
    descriptions = list(_security_group_descriptions())
    assert len(descriptions) > 10  # the scan really reads Plan A's security groups and rules
    rejected = [f"{where}: {text!r}" for where, text in descriptions if not SG_DESCRIPTION.fullmatch(text)]
    assert rejected == []
