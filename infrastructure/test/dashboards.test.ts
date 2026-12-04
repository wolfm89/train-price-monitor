import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import {
  aws_apigateway as apigateway,
  aws_cloudwatch as cloudwatch,
  aws_lambda as lambda,
  aws_sqs as sqs,
} from 'aws-cdk-lib';
import { appWidgets, scraperWidgets } from '../lib/dashboards';
import { DASHBOARD_NAMES, SCRAPER_CONFIG } from '../lib/config';

function synth(): Template {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, 'TestDashboards', { env: { account: '111111111111', region: 'eu-central-1' } });

  const fn = new lambda.Function(stack, 'Probe', {
    runtime: lambda.Runtime.NODEJS_24_X,
    handler: 'index.handler',
    code: lambda.Code.fromInline('exports.handler = async () => {};'),
  });
  const alarm = new cloudwatch.Alarm(stack, 'ProbeAlarm', {
    metric: fn.metricErrors(),
    threshold: 1,
    evaluationPeriods: 1,
  });

  new cdk.aws_cloudwatch.Dashboard(stack, 'ScraperDashboard', {
    dashboardName: DASHBOARD_NAMES.scraper,
    start: '-PT48H',
    widgets: scraperWidgets({
      batchSize: SCRAPER_CONFIG.batch_size,
      pollerFunction: fn,
      hydratorFunction: fn,
      compactorFunction: fn,
      scheduleTable: new cdk.aws_dynamodb.Table(stack, 'Schedule', {
        partitionKey: { name: 'pk', type: cdk.aws_dynamodb.AttributeType.STRING },
      }),
      dataBucket: new cdk.aws_s3.Bucket(stack, 'Data'),
      pollerLogGroup: new cdk.aws_logs.LogGroup(stack, 'PollerLogs'),
      alarms: [alarm],
    }),
  });
  const api = new apigateway.RestApi(stack, 'Api', { deployOptions: { stageName: 'prod' } });
  api.root.addMethod('GET', new apigateway.MockIntegration());

  new cdk.aws_cloudwatch.Dashboard(stack, 'BackendDashboard', {
    dashboardName: DASHBOARD_NAMES.app,
    start: '-PT48H',
    widgets: appWidgets({
      api,
      apiFunction: fn,
      refresherFunction: fn,
      dlq: new sqs.Queue(stack, 'Dlq'),
      apiLogGroup: new cdk.aws_logs.LogGroup(stack, 'ApiLogs'),
      refresherLogGroup: new cdk.aws_logs.LogGroup(stack, 'RefresherLogs'),
      alarms: [alarm],
    }),
  });

  return Template.fromStack(stack);
}

describe('Dashboards', () => {
  test('creates exactly two dashboards', () => {
    synth().resourceCountIs('AWS::CloudWatch::Dashboard', 2);
  });

  test('both dashboards default to a 48 hour window', () => {
    const template = synth();
    for (const dashboard of Object.values(template.findResources('AWS::CloudWatch::Dashboard'))) {
      expect(dashboard.Properties.DashboardBody['Fn::Join'][1]).toEqual(
        expect.arrayContaining([expect.stringContaining('-PT48H')])
      );
    }
  });

  test('each dashboard carries its key widgets', () => {
    const template = synth();
    const bodies = new Map(
      Object.values(template.findResources('AWS::CloudWatch::Dashboard')).map((dashboard) => [
        dashboard.Properties.DashboardName as string,
        JSON.stringify(dashboard.Properties.DashboardBody),
      ])
    );

    const scraper = bodies.get(DASHBOARD_NAMES.scraper) ?? '';
    for (const title of [
      'Latency — poller, hydrator and compactor duration',
      'Traffic — scrapes per run',
      'Errors — failed target scrapes',
      'Saturation — DB breaker opens (all causes)',
      'Data — price rows per run',
      'Storage — bucket size (daily)',
      'Storage — objects (daily)',
      'Alarms',
      'Diagnostics — recent failed or throttled target scrapes',
    ]) {
      expect(scraper).toContain(title);
    }

    expect(scraper).toContain('breaker opens (all causes)');
    expect(scraper).toContain('breakerMixed');

    // The gauge's warn band must sit above the projected maximum run time
    // (188-210 s at batch 20 and 3.5 s spacing) and just below the abort.
    expect(scraper).toContain('220000');
    expect(scraper).toContain('240000');

    const app = bodies.get(DASHBOARD_NAMES.app) ?? '';
    for (const title of [
      'Latency — API percentiles',
      'Traffic — requests',
      'Errors — 4xx',
      'Saturation — refresher duration',
      'Notifications — SES sends',
      'Alarms',
      'Diagnostics — recent API and refresher errors',
    ]) {
      expect(app).toContain(title);
    }
  });
});
