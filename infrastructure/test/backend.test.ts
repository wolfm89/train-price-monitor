import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { aws_cognito as cognito, aws_sns as sns } from 'aws-cdk-lib';
import { Backend } from '../lib/backend';

function synthBackend(): Template {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, 'TestBackendStack', {
    env: { account: '111111111111', region: 'eu-central-1' },
  });
  const userPool = new cognito.UserPool(stack, 'TestUserPool');
  const alertTopic = new sns.Topic(stack, 'TestAlerts');
  new Backend(stack, 'Backend', userPool, 'example.com', 'noreply@example.com', alertTopic, [
    'arn:aws:lambda:us-east-1:111111111111:function:proxy-us',
    'arn:aws:lambda:eu-central-1:111111111111:function:proxy-eu',
  ]);
  return Template.fromStack(stack);
}

describe('Backend construct', () => {
  test('aligns SQS maxReceiveCount, visibilityTimeout, cron schedule and WallClockWindow', () => {
    const template = synthBackend();

    const queues = Object.values(template.findResources('AWS::SQS::Queue'));
    const mainQueue = queues.find((queue) => queue.Properties.RedrivePolicy !== undefined);
    expect(mainQueue).toBeDefined();
    const maxReceiveCount = mainQueue!.Properties.RedrivePolicy.maxReceiveCount;
    expect(maxReceiveCount).toBe(3);
    expect(mainQueue!.Properties.VisibilityTimeout).toBe(240);

    template.hasResourceProperties('AWS::Lambda::Function', {
      Timeout: 120,
      Environment: {
        Variables: Match.objectLike({
          SQS_MAX_RECEIVE_COUNT: String(maxReceiveCount),
        }),
      },
    });

    template.hasResourceProperties('AWS::Events::Rule', {
      ScheduleExpression: 'cron(5 * * * ? *)',
    });

    template.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'TPM-App-RefresherErrors',
      Period: 3600,
      EvaluationPeriods: 2,
      EvaluationWindow: {
        WallClockWindow: {},
      },
    });
  });

  test('stays within the 4 app alarms and 3 app custom metric names', () => {
    const template = synthBackend();
    template.resourceCountIs('AWS::CloudWatch::Alarm', 4);
    const metricNames = [
      ...new Set(
        Object.values(template.findResources('AWS::Logs::MetricFilter')).map(
          (filter) => filter.Properties.MetricTransformations[0].MetricName
        )
      ),
    ].sort();
    expect(metricNames).toEqual(['RefresherErrorLogs', 'SearchErrorLogs', 'TransportRegionRotations']);
  });
});
