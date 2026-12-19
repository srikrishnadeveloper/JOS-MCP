---
title: MongoDB
tags: [mongodb, database, demo]
aliases: [mongodb notes, mongodb setup, database]
created: 2026-06-08
updated: 2026-06-08
---

# MongoDB

Fictional demo document-database notes. The store behind [[task-tracker]] — a deliberate choice by [[jordan-friend|Jordan]], who argued task documents vary too much for a rigid relational schema.

## Patterns

- Mongoose ODM for Node.js backends; the native driver for scripts
- Compound indexes for query performance — index the filter, not the hope
- TTL indexes for expiring log data
- ObjectId consistency matters: mixing string and ObjectId references for the same entity silently splits aggregation groups

## Setup

- Local development: one Docker container per project, never a shared instance
- Test databases are disposable by definition — seed scripts must be rerunnable
